"""发现宿主与文档化窄接口：用替身端口独立验证选择、拒绝与推进边界。

这里不构造 ``TestConfigurationPage``：宿主只依赖
:class:`application.ports.device_binding.DeviceBindingPort`。测试断言读取的是只读
``ConfigurationViewState``、提交的是 ``ApplyDeviceSelectionRequest``，并且 QML 宿主
只发出用户意图而不越过绑定写入的检查。
"""

import os
import re
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtWidgets import QApplication

from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control

from application.configuration_editing import ValidationIssue, ValidationResult
from application.configuration_view_model import ConfigurationViewState
from application.device_binding import (
    ApplyDeviceSelectionRequest,
    AppliedDeviceBinding,
    DeviceBindingResult,
)
from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.discovery_host import DiscoveryHost
from presentation.qt.quick.discovery_session import DiscoverySession
from presentation.qt.quick.host import QuickHost

ROOT = Path(__file__).resolve().parents[2]


def _scanner_factory(_mode):
    """宿主构造时只需要一个扫描器工厂；本组用例从不真正扫描。"""

    class _UnusedScanner:
        def scan(self, *_args, **_kwargs):
            return []

    return _UnusedScanner()


class _StubPort:
    """只实现 DeviceBindingPort 两个方法的替身；记录提交过的请求。"""

    def __init__(self, state=None, result=None):
        self.state = state or ConfigurationViewState()
        self.result = result or DeviceBindingResult()
        self.requests = []

    def view_state(self):
        return self.state

    def apply_selection(self, request):
        self.requests.append(request)
        return self.result


class _FakeIdentity:
    vendor = "Rohde&Schwarz"
    model = "SMW200A"
    full_code = "105462"
    device_key = "rohde&schwarz:105462"


class _DeviceStub:
    role = "signal_generator"
    label = None
    supply_id = None
    visa_address = "sim::sg"
    ip = "192.168.1.201"
    port = 5025
    is_known = True
    identity = _FakeIdentity()


class _DiscoveryStub:
    def __init__(self, _, assignments=(), problems=(), *, interactive=True, selectable=True):
        self._assignments = list(assignments)
        self._problems = list(problems)
        self._interactive = bool(interactive)
        self._selectable = bool(selectable)
        self.messages = []
        self.simulated = False

    def phase(self):
        return DiscoveryPhase.INTERACTIVE if self._interactive else DiscoveryPhase.IDLE

    def discovery_state(self):
        return {"selectable": self._selectable, "status": self.messages[-1] if self.messages else ""}

    def selected_assignments(self):
        return list(self._assignments), list(self._problems)

    def selected_devices(self):
        return [_DeviceStub()] if self._assignments else []

    def show_message(self, message):
        self.messages.append(message)

    def restore_scan_result_status(self):
        pass

    def shutdown(self):
        return True


class DiscoveryHostPortTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self, port):
        page = DiscoveryHost(port, scanner_factory=_scanner_factory)
        self.addCleanup(destroy_widgets, page)
        return page

    def test_constructor_takes_a_port_instead_of_a_test_config_page(self):
        page = self.make_page(_StubPort())

        self.assertFalse(hasattr(page, "test_config_page"))
        self.assertIs(page.binding_port.__class__, _StubPort)

    def test_enter_reads_the_read_only_view_state(self):
        port = _StubPort(
            ConfigurationViewState(
                bindings={
                    "signal_generator": {
                        "visa_address": "TCPIP0::10.2.3.201::inst0::INSTR",
                        "source": "legacy_config",
                    }
                },
                instrument_addresses=("TCPIP0::192.168.9.1::inst0::INSTR",),
                legacy_binding_count=1,
            )
        )
        page = self.make_page(port)
        logs = []
        page.log_message.connect(logs.append)

        page.enter()

        self.assertEqual(page.discovery.discovery_state()["subnet"], "10.2.3.0/24")
        self.assertTrue(any("未扫描确认" in line for line in logs))

    def test_enter_falls_back_to_saved_instrument_addresses(self):
        port = _StubPort(
            ConfigurationViewState(
                instrument_addresses=("TCPIP0::192.168.9.1::inst0::INSTR",)
            )
        )
        page = self.make_page(port)

        page.enter()

        self.assertEqual(page.discovery.discovery_state()["subnet"], "192.168.9.0/24")

    def test_next_submits_an_apply_request_and_navigates_only_on_success(self):
        result = DeviceBindingResult(
            bindings={"signal_generator": {"visa_address": "sim::sg"}},
            applied=(
                AppliedDeviceBinding(
                    role="signal_generator",
                    model="SMW200A",
                    full_code="105462",
                    ip="192.168.1.201",
                ),
            ),
        )
        port = _StubPort(result=result)
        page = self.make_page(port)
        page.discovery = _DiscoveryStub(
            None,
            assignments=[{"role": "signal_generator", "address": "sim::sg"}],
        )
        requested = []
        page.next_requested.connect(lambda: requested.append(True))

        page.request_next()

        self.assertEqual(len(port.requests), 1)
        self.assertIsInstance(port.requests[0], ApplyDeviceSelectionRequest)
        self.assertEqual(port.requests[0].devices[0].role, "signal_generator")
        self.assertEqual(requested, [True])

    def test_next_stays_when_the_port_rejects_the_selection(self):
        rejected = DeviceBindingResult(
            validation=ValidationResult.of(
                ValidationIssue(
                    path="device_bindings.role",
                    code="device_binding.duplicate_role",
                    message="角色被重复选择",
                )
            )
        )
        port = _StubPort(result=rejected)
        page = self.make_page(port)
        page.discovery = _DiscoveryStub(
            None, assignments=[{"role": "signal_generator", "address": "sim::sg"}]
        )
        requested = []
        page.next_requested.connect(lambda: requested.append(True))

        page.request_next()

        self.assertEqual(len(port.requests), 1)
        self.assertEqual(requested, [])

    def test_next_does_not_submit_when_nothing_is_checked(self):
        port = _StubPort()
        page = self.make_page(port)
        page.discovery = _DiscoveryStub(None, assignments=[])
        requested = []
        page.next_requested.connect(lambda: requested.append(True))

        page.request_next()

        self.assertEqual(port.requests, [])
        self.assertEqual(requested, [])

    def test_connect_button_no_longer_exists(self):
        """连接仪器已并入测试配置页的最终动作：发现宿主没有连接入口。"""
        page = self.make_page(_StubPort())

        self.assertFalse(hasattr(page, "connect_btn"))
        self.assertFalse(hasattr(page, "connect_requested"))

    def test_next_is_blocked_until_this_scan_has_an_interactive_result(self):
        """程序化调用也不能绕过“先查找”：没有本次可交互结果时不写绑定、不跳页。"""
        port = _StubPort()
        page = self.make_page(port)
        page.discovery = _DiscoveryStub(
            None,
            assignments=[{"role": "signal_generator", "address": "sim::sg"}],
            interactive=False,
        )
        requested = []
        page.next_requested.connect(lambda: requested.append(True))

        page.request_next()

        self.assertEqual(port.requests, [])
        self.assertEqual(requested, [])
        self.assertTrue(page.discovery.messages)

    def test_next_is_blocked_when_the_result_has_no_selectable_device(self):
        page = self.make_page(_StubPort())
        page.discovery = _DiscoveryStub(None, assignments=[], selectable=False)
        requested = []
        page.next_requested.connect(lambda: requested.append(True))

        page.request_next()

        self.assertEqual(requested, [])
        self.assertTrue(page.discovery.messages)


class DiscoveryHostBoundaryTests(unittest.TestCase):
    """静态边界：宿主不回读配置页，也不自己构造它。"""

    def test_module_never_reaches_into_the_configuration_page(self):
        source = (ROOT / "presentation" / "qt" / "discovery_host.py").read_text(
            encoding="utf-8-sig"
        )

        for fragment in (
            "self.test_config_page",
            "from .test_configuration_page",
            "TestConfigurationPage(",
            "test_config_page.device_bindings",
            "test_config_page.config",
        ):
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, source)

    def test_host_does_not_embed_styles_or_retired_designer_skeleton(self):
        source = (ROOT / "presentation" / "qt" / "discovery_host.py").read_text(
            encoding="utf-8-sig"
        )

        self.assertNotIn("load_ui", source)
        self.assertNotIn("setStyleSheet", source)
        self.assertNotRegex(source, re.compile(r"#[0-9A-Fa-f]{6}"))
        self.assertNotIn("font-size", source)


class DiscoveryHostQmlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self):
        page = DiscoveryHost(_StubPort(), scanner_factory=_scanner_factory)
        self.addCleanup(destroy_widgets, page)
        page.resize(1200, 900)
        page.show()
        self.app.processEvents()
        return page

    def test_host_mounts_the_qml_discovery_view(self):
        page = self.make_page()

        host = page.findChild(QuickHost)
        self.assertIsNotNone(host)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())
        self.assertEqual(quick_control(host, "discoveryTitle").property("text"), "仪表配置")
        self.assertTrue(quick_control(host, "discoveryWelcome").isVisible())
        self.assertTrue(quick_control(host, "discoveryScan").isVisible())
        self.assertFalse(quick_control(host, "discoverySelectAll").isVisible())
        self.assertFalse(quick_control(host, "discoveryApply").isVisible())

    def test_host_does_not_expose_retired_widget_controls(self):
        page = self.make_page()

        for name in ("next_btn", "select_all_btn", "title_label", "animation_overlay"):
            self.assertFalse(hasattr(page, name), name)
        self.assertIsInstance(page.discovery, DiscoverySession)


if __name__ == "__main__":
    unittest.main()
