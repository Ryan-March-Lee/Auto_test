"""The independent configuration wizard, without a Widgets host or equipment."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QGuiApplication

from infrastructure.filesystem.paths import PathService
from presentation.qt.quick.configuration_window import build_configuration_window
from tests.integration.test_gui_two_phase_flow import _fully_valid_gui_config
from tests.support.quick_controls import click_quick_control


class IndependentWizardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        paths = PathService(Path(temporary.name))
        paths.config_file.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        self.engine, self.window, self.wizard = build_configuration_window(paths=paths)
        self.addCleanup(self.destroy_window)
        self.window.show()
        self.app.processEvents()

    def destroy_window(self):
        self.window.close()
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def click(self, name):
        click_quick_control(self.window, name)
        self.app.processEvents()

    def test_modes_share_one_coordinator_and_publish_session_reset(self):
        coordinator = self.wizard.coordinator
        resets = []
        self.wizard.sessionReset.connect(lambda: resets.append(True))
        self.click("wizardMotion")
        self.assertFalse(self.wizard.motionEnabled)
        self.click("welcomeWithDriver")
        self.assertEqual(self.wizard.page, "discovery")
        self.assertTrue(coordinator.config["driver_mode"]["enabled"])
        self.click("discoveryWelcome")
        self.assertEqual(self.wizard.page, "welcome")
        self.click("welcomeWithoutDriver")
        self.assertIs(self.wizard.coordinator, coordinator)
        self.assertFalse(coordinator.config["driver_mode"]["enabled"])
        self.assertEqual(len(resets), 3)
