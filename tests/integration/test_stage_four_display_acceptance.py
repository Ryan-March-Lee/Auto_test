"""Exercise the QML display-only walkthrough without opening hardware resources."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtWidgets import QApplication

from application.ports.device_discovery import SCAN_MODE_NETWORK
from infrastructure.filesystem.paths import PathService
from tests.support.qt_cleanup import destroy_qml_window
from tests.support.quick_controls import quick_control
from tools.launch_stage_four_display_acceptance import build_display_window, prepare_display_data


class StageFourDisplayAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_qml_display_walkthrough_reaches_configuration_without_a_connection(self):
        with TemporaryDirectory() as root:
            paths = PathService(Path(root))
            prepare_display_data(paths)
            engine, window, wizard = build_display_window(paths)
            self.addCleanup(self._destroy, window, engine, wizard)
            window.show()
            self.check_display_walkthrough(window, wizard)

    @staticmethod
    def _destroy(window, engine, wizard):
        wizard.workspace.release_sessions()
        if engine is not None and not engine.is_destroyed:
            if window is not None and window.isVisible():
                window.close()
                if wizard.closeConfirmationOpen:
                    wizard.confirmClose(True)
            destroy_qml_window(window, engine, close=False)

    def check_display_walkthrough(self, window, wizard):
        wizard.start_session(False)
        self.wait_until(lambda: wizard.page == "discovery")
        discovery = wizard.discovery
        with self.assertRaises(ValueError):
            discovery.scanner_factory(SCAN_MODE_NETWORK)
        discovery.request("scan")
        self.assertIsNotNone(discovery.worker)
        self.assertTrue(discovery.worker.wait(5000))
        self.wait_until(lambda: discovery.phase().value == "interactive")
        discovery.dealFinished()
        discovery.request("all")
        discovery.request("apply")
        self.wait_until(lambda: wizard.page == "rack")
        for index, supply in enumerate(("DP8B1519", "DP8B0950", "DP8B0885")):
            wizard.rack.place(supply, index)
        self.wait_until(lambda: wizard.rack.slots() == {
            "DP8B1519": 0, "DP8B0950": 1, "DP8B0885": 2,
        })
        wizard.rack.request("next")
        self.wait_until(lambda: wizard.page == "power")
        wizard.power.request("next")
        self.wait_until(lambda: wizard.page == "test")
        finalize = quick_control(window, "configurationFinalize")
        self.assertFalse(finalize.isEnabled())
        wizard.finalize()
        self.assertIsNone(wizard.coordinator.measurement_session.prepared_run)
        self.assertFalse(wizard.coordinator.measurement_session.is_simulated_run_active())
        self.assertIsNone(wizard.coordinator.instrument_ctrl)
        self.assertFalse(wizard.coordinator.controller.is_busy)

    def wait_until(self, condition, *, timeout_s=10.0):
        deadline = monotonic() + timeout_s
        while monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            sleep(0.01)
        self.app.processEvents()
        self.assertTrue(condition())
