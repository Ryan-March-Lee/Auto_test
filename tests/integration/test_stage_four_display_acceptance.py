"""Exercise both display-only assemblies without opening hardware resources."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from application.ports.device_discovery import SCAN_MODE_NETWORK
from infrastructure.filesystem.paths import PathService
from presentation.qt.quick.host import QuickHost
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control
from tools.launch_stage_four_display_acceptance import build_display_window, prepare_display_data


class StageFourDisplayAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_both_layouts_reach_configuration_without_a_connection(self):
        for quick in (True, False):
            with self.subTest(quick=quick), TemporaryDirectory() as root:
                paths = PathService(Path(root))
                prepare_display_data(paths)
                window = build_display_window(paths, quick=quick)
                try:
                    self.check_display_walkthrough(window, quick=quick)
                finally:
                    destroy_widgets(window)

    def check_display_walkthrough(self, window, *, quick):
        window.show()
        self.assertIsNotNone(
            window.welcome_page.findChild(QuickHost),
            "欢迎页已统一为 QML 宿主",
        )
        window.measurement_workspace.animations_changed.emit(False)
        window.welcome_page.mode_selected.emit(False)
        page = window.connection_page
        self.assertIsNotNone(
            page.findChild(QuickHost),
            "仪表配置步骤已统一为 QML 宿主",
        )
        discovery = page.discovery
        with self.assertRaises(ValueError):
            discovery.scanner_factory(SCAN_MODE_NETWORK)
        discovery.request("scan")
        self.assertIsNotNone(discovery.worker)
        self.assertTrue(discovery.worker.wait(5000))
        self.wait_until(lambda: discovery.phase().value == "interactive")
        self.assertEqual(len(discovery.dealCards), 6)
        page.request_select_all()
        page.request_next()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        for index, supply in enumerate(("DP8B1519", "DP8B0950", "DP8B0885")):
            window.rack_page.place_supply(supply, index)
        self.wait_until(
            lambda: not window.rack_page.transition_running()
            and window.rack_page.state["ready"]
        )
        window.rack_page.request_next()
        self.wait_until(
            lambda: window.view_stack.currentWidget() is window.power_page
            and window.power_page.findChild(QuickHost).status() == QuickHost.Status.Ready
        )
        self.assertIs(window.view_stack.currentWidget(), window.power_page)
        window.power_page.finish_card_morph()
        window.power_page.request("next")
        self.app.processEvents()
        test_page = window.test_config_page
        self.assertIs(window.tab_widget.currentWidget(), test_page)
        host = test_page.findChild(QuickHost)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())
        self.assertFalse(quick_control(host, "configurationFinalize").isEnabled())
        with patch.object(window.coordinator, "finalize_configuration") as finalize:
            test_page.finalize_run_requested.emit()
            finalize.assert_not_called()
        self.assertIsNone(window.coordinator.instrument_worker)
        self.assertIsNone(window.prepared_run)

    def wait_until(self, condition):
        for _attempt in range(100):
            if condition():
                return
            QTest.qWait(50)
        self.assertTrue(condition())
