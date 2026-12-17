"""QML 仪表配置宿主与发现面板的接线：整屏步骤、选择写入和 QML 动作。"""

from PySide6.QtCore import Qt

from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.quick.discovery_session import DiscoverySession
from presentation.qt.quick.host import QuickHost
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import wait_for_quick

from .support import DiscoveryHostTestCase


class DiscoveryHostLayoutTests(DiscoveryHostTestCase):
    """整屏步骤由 QML 宿主装配；面板继续拥有发现流程，配置页只负责绑定写入。"""

    def _host(self):
        host = self.connection.findChild(QuickHost)
        self.assertIsNotNone(host)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())
        return host

    def _wait_actions_ready(self):
        host = self._host()
        apply = quick_control(host, "discoveryApply")
        row = quick_control(host, "discoveryActionsRow")
        self.assertTrue(
            wait_for_quick(lambda: apply.isVisible() and row.isEnabled(), 3000),
            "QML 发现页结果落位后动作行没有恢复可操作",
        )
        self.app.processEvents()
        return host

    def test_page_builds_the_discovery_panel_in_a_qml_host(self):
        page = self.make_page()
        self.assertIsInstance(self.connection.discovery, DiscoverySession)
        self.assertTrue(self.connection._quick_view is self.connection.discovery)
        self.assertIsNotNone(self._host())
        # 面板只归发现宿主所有：配置页不再登记或持有它，回写出配置会话完成。
        self.assertFalse(hasattr(page, "discovery_panel"))
        self.assertFalse(hasattr(page, "attach_discovery_panel"))
        self.assertTrue(hasattr(page, "apply_device_selection"))
        self.assertFalse(hasattr(page, "apply_discovered_devices"))

    def test_qml_shows_title_link_and_hides_actions_before_results(self):
        self.make_page()
        host = self._host()
        self.assertEqual(quick_control(host, "discoveryTitle").property("text"), "仪表配置")
        self.assertTrue(quick_control(host, "discoveryWelcome").isVisible())
        self.assertTrue(quick_control(host, "discoveryScan").isVisible())
        self.assertFalse(quick_control(host, "discoverySelectAll").isVisible())
        self.assertFalse(quick_control(host, "discoveryApply").isVisible())

    def test_entering_the_page_resets_stale_scan_results(self):
        """再次进入本步时，上一次的结果不能冒充本次的发现结果。"""
        self.make_page()
        panel = self.panel
        self.run_scan(panel)
        self.assertTrue(panel.card_headings())
        self.assertTrue(self.connection._quick_view.rowCount() > 0)

        self.connection.enter()
        self.app.processEvents()

        self.assertEqual(panel.card_headings(), [])
        self.assertEqual(panel.status_label.text(), "")
        self.assertFalse(panel.status_label.isVisible())
        self.assertEqual(self.connection._quick_view.rowCount(), 0)
        self.assertFalse(quick_control(self._host(), "discoveryApply").isVisible())

    def test_scan_subnet_defaults_to_the_bound_device_address(self):
        self.make_page(
            {
                "test_frequencies": [1.0],
                "instruments": {
                    "power_supplies": {},
                    "signal_generator": {
                        "address": "TCPIP0::192.168.1.201::inst0::INSTR",
                        "enabled": True,
                    },
                },
                "device_bindings": {
                    "signal_generator": {
                        "visa_address": "TCPIP0::10.2.3.201::inst0::INSTR",
                        "device_key": "rohde&schwarz:105462",
                    }
                },
            }
        )
        self.assertEqual(self.panel.session.discovery_state()["subnet"], "10.2.3.0/24")
        self.assertEqual(self.connection._quick_view.state["subnet"], "10.2.3.0/24")

    def test_connection_box_has_no_manual_address_widgets(self):
        """仪器连接只有“扫描后勾选”一套逻辑：不再逐台填写地址或勾选启用。"""
        page = self.make_page()
        self.assertEqual(quick_control(self._host(), "discoveryResultsBox").objectName(), "discoveryResultsBox")
        for widget in (
            "sg_address", "sg_enabled", "sa_address", "sa_enabled",
            "ps1_address", "ps1_enabled", "ps4_address", "ps4_enabled",
        ):
            self.assertFalse(hasattr(page, widget), f"不应再存在手工地址控件 {widget}")

    def test_mode_switch_updates_the_qml_projection(self):
        self.make_page()
        host = self._host()
        binding = self.connection._quick_view
        self.assertEqual(binding.state["mode"], 0)
        simulated_hint = binding.state["hint"]
        binding.chooseMode(1)
        self.app.processEvents()
        self.assertEqual(binding.state["mode"], 1)
        self.assertEqual(quick_control(host, "scanMode").property("currentIndex"), 1)
        self.assertNotEqual(binding.state["hint"], simulated_hint)
        binding.chooseMode(0)
        self.app.processEvents()
        self.assertEqual(binding.state["mode"], 0)
        self.assertEqual(binding.state["hint"], simulated_hint)

    def test_select_all_and_back_drive_the_qml_actions(self):
        self.make_page()
        panel = self.panel
        self.run_scan(panel)
        host = self._wait_actions_ready()
        select_all = quick_control(host, "discoverySelectAll")
        apply = quick_control(host, "discoveryApply")
        self.assertTrue(select_all.isVisible())
        self.assertTrue(select_all.isEnabled())
        self.assertFalse(apply.isEnabled())

        click_quick_control(host, "discoverySelectAll")
        self.app.processEvents()
        self.assertTrue(panel.all_selectable_selected())
        self.assertFalse(select_all.isEnabled())
        self.assertTrue(apply.isEnabled())

        heading = next(card.data.heading for card in panel.cards() if card.checkable)
        for card in panel.cards():
            if card.checkable:
                panel.set_card_checked(card.data.heading, False)
        self.app.processEvents()
        self.assertTrue(select_all.isEnabled())
        self.assertFalse(apply.isEnabled())

        panel.set_card_checked(heading, True)
        self.app.processEvents()
        self.assertTrue(apply.isEnabled())
        click_quick_control(host, "discoveryClear")
        self.app.processEvents()
        self.assertFalse(apply.isVisible())
        self.assertEqual(panel.box_state(), "idle")

    def test_return_welcome_link_emits_the_host_signal(self):
        self.make_page()
        requested = []
        self.connection.return_welcome_requested.connect(lambda: requested.append(True))
        host = self._host()
        click_quick_control(host, "discoveryWelcome")
        self.app.processEvents()
        self.assertEqual(requested, [True])

    def test_clicking_qml_cards_toggles_only_selectable_devices(self):
        self.make_page()
        panel = self.run_scan(self.panel)
        host = self._wait_actions_ready()
        cards = panel.session.dealCards
        selectable = next(card for card in cards if card["selectable"])
        blocked = next(card for card in cards if not card["selectable"])

        click_quick_control(host, f"discovered_{selectable['key']}")
        self.app.processEvents()
        self.assertEqual([card["key"] for card in panel.session.selectedCards], [selectable["key"]])
        self.assertTrue(quick_control(host, "discoveryApply").isEnabled())
        click_quick_control(host, f"discovered_{blocked['key']}")
        self.assertEqual([card["key"] for card in panel.session.selectedCards], [selectable["key"]])
        click_quick_control(host, f"discovered_{selectable['key']}")
        self.app.processEvents()
        self.assertEqual(panel.session.selectedCards, [])

    def test_resume_keeps_results_and_selection(self):
        self.make_page()
        panel = self.panel
        self.run_scan(panel)
        heading = next(card.data.heading for card in panel.cards() if card.checkable)
        panel.set_card_checked(heading, True)
        self.app.processEvents()

        self.connection.resume()
        self.app.processEvents()

        self.assertEqual(panel.box_state(), "results")
        self.assertTrue(panel.card_checked(heading))
        self.assertTrue(quick_control(self._host(), "discoveryApply").isVisible())


class DiscoveryHostNextWriteTests(DiscoveryHostTestCase):
    """QML “下一步”就是写入点：勾选结果整批替换配置里的设备绑定。"""

    def _scan(self):
        panel = self.panel
        return self.run_scan(panel)

    def _host(self):
        host = self.connection.findChild(QuickHost)
        self.assertIsNotNone(host)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())
        return host

    def _click_qml_apply(self):
        host = self._host()
        apply = quick_control(host, "discoveryApply")
        row = quick_control(host, "discoveryActionsRow")
        self.assertTrue(
            wait_for_quick(lambda: apply.isVisible() and row.isEnabled(), 3000),
            "QML 发现页结果落位后动作行没有恢复可操作",
        )
        click_quick_control(host, "discoveryApply")
        self.app.processEvents()

    def test_the_panel_has_no_apply_or_clear_buttons(self):
        self.make_page()
        panel = self.panel

        self.assertFalse(hasattr(panel, "apply_btn"))
        self.assertFalse(hasattr(panel, "clear_btn"))
        self.assertFalse(hasattr(panel, "request_clear"))

    def test_next_writes_the_checked_devices_before_leaving(self):
        page = self.make_page()
        panel = self._scan()
        panel.set_card_checked("SMW200A（105462）", True)
        requested = []
        messages = []
        scan_status = panel.status_label.text()
        page.discovery_message.connect(messages.append)
        self.connection.next_requested.connect(lambda: requested.append(True))

        self._click_qml_apply()

        self.assertEqual(requested, [True], "写入成功后要进入下一页")
        self.assertTrue(any("已应用发现设备" in message for message in messages))
        self.connection.resume()
        self.assertEqual(panel.status_label.text(), scan_status)
        self.assertEqual(panel.status_label.isVisible(), bool(scan_status))
        self.assertEqual(set(page.device_bindings), {"signal_generator"})
        self.assertEqual(
            page.build_config()["instruments"]["signal_generator"]["address"],
            "TCPIP0::192.168.1.201::inst0::INSTR",
        )

    def test_next_with_results_and_nothing_checked_is_blocked(self):
        """扫描出结果却一台没勾：按钮停在灰色不可点，程序化推进也被拒绝。"""
        page = self.make_page()
        panel = self._scan()
        requested = []
        self.connection.next_requested.connect(lambda: requested.append(True))
        host = self._host()
        apply = quick_control(host, "discoveryApply")
        self.assertTrue(wait_for_quick(lambda: apply.isVisible(), 3000))
        self.assertFalse(apply.isEnabled(), "没有勾选设备时按钮应是灰色不可点")
        click_quick_control(host, "discoveryApply")
        self.assertEqual(requested, [], "不可点的按钮不能推进")

        # 界面状态不能替代写入规则：直接调用入口仍要给出原因并留在本步。
        self.connection.request_next()
        self.app.processEvents()
        self.assertEqual(requested, [])
        self.assertEqual(page.device_bindings, {})
        self.assertIn("请先勾选", panel.status_label.text())
        self.assertIn("请先勾选", quick_control(host, "discoveryStatus").property("text"))

    def test_next_is_blocked_when_the_selection_has_a_problem(self):
        """勾选结果本身有歧义（同一角色两台设备）时留在本步，不写半份绑定。"""
        from domain.instruments.models import InstrumentIdentity
        from infrastructure.discovery.instrument_discovery import (
            SCAN_MODE_SIMULATED,
            build_scanner,
        )
        from infrastructure.persistence.instrument_registry import InstrumentRegistry

        from .support import SMW_IDN

        second_smw = "Rohde&Schwarz,SMW200A,1412.0000K02/200001,5.20.043.47"

        def factory(_mode):
            registry = InstrumentRegistry()
            registry.upsert(InstrumentIdentity.from_idn(SMW_IDN), role="signal_generator")
            registry.upsert(
                InstrumentIdentity.from_idn(second_smw), role="signal_generator"
            )
            return build_scanner(
                registry=registry,
                mode=SCAN_MODE_SIMULATED,
                responses={
                    ("192.168.1.201", 5025): SMW_IDN,
                    ("192.168.1.203", 5025): second_smw,
                },
                timeout_s=0.02,
            )

        page = self.make_page()
        panel = self.panel
        panel.scanner_factory = factory
        panel = self._scan()
        for heading in panel.card_headings():
            panel.set_card_checked(heading, True)
        requested = []
        self.connection.next_requested.connect(lambda: requested.append(True))

        self._click_qml_apply()

        self.assertEqual(requested, [])
        self.assertEqual(page.device_bindings, {})
        self.assertIn("重复选择", panel.status_label.text())

    def test_next_before_any_scan_is_refused_even_with_saved_bindings(self):
        """未查找时不能沿用已保存的绑定进入测试配置页：页面不提供绕过查找的入口。"""
        page = self.make_page(
            {
                "test_frequencies": [1.0],
                "instruments": {"power_supplies": {}},
                "device_bindings": {
                    "signal_generator": {
                        "full_code": "105462",
                        "device_key": "rohde&schwarz:105462",
                    }
                },
            }
        )
        requested = []
        self.connection.next_requested.connect(lambda: requested.append(True))
        host = self._host()
        self.assertFalse(quick_control(host, "discoveryApply").isVisible())
        self.assertFalse(quick_control(host, "discoveryApply").isEnabled())

        # 直接调用宿主的推进入口也不能绕过：必须先从本次扫描结果中选择设备。
        self.connection.request_next()
        self.app.processEvents()

        self.assertEqual(requested, [])
        self.assertIn("signal_generator", page.device_bindings)
        self.assertIn("请先查找设备", self.panel.status_label.text())

    def test_next_appears_only_after_a_selectable_result(self):
        self.make_page()
        panel = self.panel
        host = self._host()
        apply = quick_control(host, "discoveryApply")
        self.assertFalse(apply.isVisible(), "首次查找前隐藏")
        panel.request_scan()
        self.app.processEvents()
        self.assertFalse(apply.isVisible(), "扫描中隐藏")
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.assertTrue(wait_for_quick(lambda: apply.isVisible(), 3000), "有可应用结果后才显示")
        self.assertTrue(
            wait_for_quick(
                lambda: quick_control(host, "discoveryActionsRow").isEnabled(), 3000
            )
        )
        self.assertFalse(apply.isEnabled(), "有结果但一台没勾时按钮不可点")
        heading = next(card.data.heading for card in panel.cards() if card.checkable)
        panel.set_card_checked(heading, True)
        self.app.processEvents()
        self.assertTrue(apply.isEnabled(), "勾选设备后按钮可点")
        panel.set_card_checked(heading, False)
        self.app.processEvents()
        self.assertFalse(apply.isEnabled(), "取消勾选后按钮回到不可点")

        click_quick_control(host, "discoveryClear")
        self.app.processEvents()
        self.assertFalse(apply.isVisible(), "返回后重新隐藏")

    def test_close_event_refuses_when_scan_thread_cannot_stop(self):
        from unittest.mock import Mock

        self.make_page()
        original = self.connection.discovery
        panel = Mock()
        panel.shutdown.return_value = False
        self.connection.discovery = panel
        logs = []
        self.connection.log_message.connect(logs.append)
        event = Mock()
        try:
            self.connection.closeEvent(event)
        finally:
            self.connection.discovery = original
        event.ignore.assert_called_once_with()
        self.assertIn("设备扫描线程未能在关闭期限内停止", logs)
