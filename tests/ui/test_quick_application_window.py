import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Property
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.application_window import load_application_window
from presentation.qt.quick.configuration_window import WIZARD_THEME, run_application
from presentation.qt.quick.welcome import WelcomeBinding
from presentation.qt.window_close import WindowCloseBinding
from presentation.qt.window_geometry import WINDOW_SIZE_HINT


class QuickApplicationWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_window_loads_outside_repository_and_fits_available_screen(self):
        class Navigation(QObject):
            page = Property(str, lambda self: "welcome", constant=True)
            motionEnabled = Property(bool, lambda self: False, constant=True)
            message = Property(str, lambda self: "", constant=True)
            snapshotPickerOpen = Property(bool, lambda self: False, constant=True)
            snapshotNameOpen = Property(bool, lambda self: False, constant=True)
            closeConfirmationOpen = Property(bool, lambda self: False, constant=True)
            entries = Property("QVariantList", lambda self: [], constant=True)

        nav = Navigation()
        welcome = WelcomeBinding(None, nav)
        close_binding = WindowCloseBinding(lambda: True, nav)
        with TemporaryDirectory() as outside:
            previous = Path.cwd()
            os.chdir(outside)
            try:
                engine, window = load_application_window({
                    "wizard": nav, "welcomeForm": welcome, "tokens": WIZARD_THEME,
                    "discoveryForm": nav, "rackForm": nav, "testForm": nav, "powerForm": nav,
                    "snapshotForm": nav, "snapshotNameForm": nav,
                    "closeBinding": close_binding, "workspaceForm": None,
                })
            finally:
                os.chdir(previous)
        engine.deleteLater()
        self.addCleanup(QCoreApplication.sendPostedEvents, None, QEvent.Type.DeferredDelete)
        self.assertEqual(window.objectName(), "configurationWindow")
        self.assertFalse(window.isVisible())
        screen = window.screen().availableGeometry()
        geometry = window.geometry()
        self.assertTrue(screen.contains(geometry))
        self.assertLessEqual(geometry.width(), min(WINDOW_SIZE_HINT.width(), int(screen.width() * .92)))
        self.assertLessEqual(geometry.height(), min(WINDOW_SIZE_HINT.height(), int(screen.height() * .92)))
        self.assertLessEqual((screen.center() - geometry.center()).manhattanLength(), 2)

    def test_missing_qml_type_includes_source_file_and_line(self):
        with TemporaryDirectory() as outside:
            source = Path(outside) / "ConfigurationWindow.qml"
            source.write_text("import QtQuick\nimport QtQuick.Controls.Basic\nApplicationWindow {\n"
                              "    MissingPage {}\n}\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, r"ConfigurationWindow\.qml:4:\d+: MissingPage"):
                load_application_window({}, source=source)

    def test_preview_event_loop_starts_one_independent_window(self):
        from PySide6.QtGui import QGuiApplication

        from presentation.qt.quick.configuration_window import build_configuration_window

        def check_window():
            windows = [window for window in self.app.topLevelWindows() if window.isVisible()]
            self.assertEqual([window.objectName() for window in windows], ["configurationWindow"])
            windows[0].close()
            self.app.processEvents()
            self.assertFalse(windows[0].isVisible())
            return 0

        with (patch("presentation.qt.quick.configuration_window.build_configuration_window",
                    wraps=build_configuration_window) as build,
              patch.object(QGuiApplication, "exec", side_effect=check_window),
              patch.object(QApplication, "exec", side_effect=check_window)):
            self.assertEqual(run_application([]), 0)
            build.assert_called_once_with()
