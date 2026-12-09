import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import weakref
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject, Property, QUrl, SignalInstance
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.application_window import ApplicationWindowEngine, load_application_window
from presentation.qt.quick.configuration_window import WIZARD_THEME
from presentation.qt.quick.welcome import WelcomeBinding
from presentation.qt.window_close import WindowCloseBinding
from presentation.qt.window_geometry import WINDOW_SIZE_HINT
from tests.support.qt_cleanup import destroy_qml_window, flush_deferred_deletes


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
        self.addCleanup(engine.destroy)
        self.assertEqual(window.objectName(), "configurationWindow")
        self.assertFalse(window.isVisible())
        screen = window.screen().availableGeometry()
        geometry = window.geometry()
        self.assertTrue(screen.contains(geometry))
        self.assertLessEqual(geometry.width(), min(WINDOW_SIZE_HINT.width(), int(screen.width() * .92)))
        self.assertLessEqual(geometry.height(), min(WINDOW_SIZE_HINT.height(), int(screen.height() * .92)))
        self.assertLessEqual((screen.center() - geometry.center()).manhattanLength(), 2)

    def test_public_destroy_is_idempotent_and_releases_root(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "Probe.qml"
            source.write_text('import QtQuick\nWindow { objectName: "probe" }\n', encoding="utf-8")
            engine, window = load_application_window({}, source=source, fit_to_screen=False)
        root_ref, engine_ref = destroy_qml_window(window, engine)
        del window, engine
        self.assertIsNone(root_ref())
        self.assertIsNone(engine_ref())

    def test_invalid_root_cleans_up_the_unreturned_engine(self):
        engines = []

        def build_engine():
            engine = ApplicationWindowEngine()
            engines.append(weakref.ref(engine))
            return engine

        with TemporaryDirectory() as directory:
            source = Path(directory) / "NotAWindow.qml"
            source.write_text('import QtQuick\nItem {}\n', encoding="utf-8")
            with patch("presentation.qt.quick.application_window.ApplicationWindowEngine",
                       side_effect=build_engine):
                with self.assertRaisesRegex(RuntimeError, "expected one ApplicationWindow"):
                    load_application_window({}, source=source, fit_to_screen=False)
        flush_deferred_deletes()
        self.assertEqual(len(engines), 1)
        self.assertIsNone(engines[0]())

    def test_destroyed_engine_rejects_loading(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "Probe.qml"
            source.write_text('import QtQuick\nWindow {}\n', encoding="utf-8")
            engine, _window = load_application_window({}, source=source, fit_to_screen=False)
            engine.destroy()
            engine.destroy()
            self.assertTrue(engine.is_destroyed)
            self.assertIsInstance(engine.destroyed, SignalInstance)
            with self.assertRaisesRegex(RuntimeError, "已销毁"):
                engine.load(QUrl.fromLocalFile(str(source)))
            flush_deferred_deletes()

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

from shiboken6 import isValid

names = []
assembled_refs = []
build = configuration_window.build_configuration_window

def build_and_schedule_close():
    assembled = build()
    assembled_refs.extend(assembled[:2])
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
assert len(assembled_refs) == 2
engine, root = assembled_refs
assert engine.is_destroyed
assert not isValid(engine)
assert not isValid(root)
"""
        completed = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
