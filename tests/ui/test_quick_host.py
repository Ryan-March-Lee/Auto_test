import gc
import os
import tempfile
import unittest
import weakref
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, SignalInstance  # noqa: E402
from shiboken6 import isValid  # noqa: E402
from PySide6.QtQuickWidgets import QQuickWidget  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from presentation.qt.quick.host import QuickHost  # noqa: E402
from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes  # noqa: E402


class QuickHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = QuickHost()
        self.addCleanup(destroy_widgets, self.host)

    def test_loads_a_component_with_initial_properties(self):
        adapter = QObject(self.host)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "Probe.qml"
            source.write_text(
                'import QtQuick\nItem { required property QtObject adapter; objectName: "probe" }\n',
                encoding="utf-8",
            )
            self.host.load_component(source, {"adapter": adapter})

        self.assertEqual(self.host.status(), QQuickWidget.Status.Ready)
        root = self.host.rootObject()
        self.assertEqual(root.objectName(), "probe")
        self.assertIs(root.property("adapter"), adapter)

    def test_destroy_is_idempotent_releases_root_and_rejects_reload(self):
        adapter = QObject(self.host)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "Probe.qml"
            source.write_text(
                'import QtQuick\nItem { required property QtObject adapter; objectName: "probe" }\n',
                encoding="utf-8",
            )
            self.host.load_component(source, {"adapter": adapter})
        root = self.host.rootObject()
        root_ref = weakref.ref(root)
        self.host.destroy()
        self.host.destroy()
        self.assertTrue(self.host.is_destroyed)
        self.assertIsInstance(self.host.destroyed, SignalInstance)
        with self.assertRaisesRegex(RuntimeError, "已销毁"):
            self.host.load_component("Probe.qml", {})
        flush_deferred_deletes()
        self.assertFalse(isValid(self.host))
        self.assertFalse(isValid(root))
        del root
        gc.collect()
        self.assertIsNone(root_ref())

    def test_reports_a_missing_resource(self):
        with self.assertLogs("presentation.qt.quick.host", level="ERROR") as log:
            self.host.load_component("Missing.qml", {})

        self.assertEqual(self.host.status(), QQuickWidget.Status.Error)
        self.assertIsNone(self.host.rootObject())
        self.assertIn("Missing.qml", log.output[0])
        self.assertIn("No such file", log.output[0])

    def test_reports_source_and_line_for_invalid_qml(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "Broken.qml"
            source.write_text("import QtQuick\nItem { @ }\n", encoding="utf-8")
            with self.assertLogs("presentation.qt.quick.host", level="ERROR") as log:
                self.host.load_component(source, {})

        self.assertEqual(self.host.status(), QQuickWidget.Status.Error)
        self.assertIn("Broken.qml:2", log.output[0])
        self.assertIn("token", log.output[0])
