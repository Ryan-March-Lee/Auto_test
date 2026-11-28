import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Property
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.application_window import load_application_window
from presentation.qt.quick.configuration_window import WIZARD_THEME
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
        # Other UI tests share a QApplication. Use the production QGuiApplication
        # path in an isolated process and let the normal close handler end its loop.
        script = """
from unittest.mock import patch
from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from presentation.qt.quick import configuration_window

names = []
build = configuration_window.build_configuration_window

def build_and_schedule_close():
    assembled = build()
    QTimer.singleShot(0, close_preview)
    return assembled

def close_preview():
    app = QGuiApplication.instance()
    windows = [window for window in app.topLevelWindows() if window.isVisible()]
    names.extend(window.objectName() for window in windows)
    if names != ['configurationWindow']:
        app.exit(1)
        return
    windows[0].close()

assert QGuiApplication.instance() is None
with patch.object(configuration_window, 'build_configuration_window', side_effect=build_and_schedule_close) as assemble:
    assert configuration_window.run_application([]) == 0, names
    assemble.assert_called_once_with()
assert names == ['configurationWindow'], names
"""
        completed = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
