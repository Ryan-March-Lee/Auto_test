"""单独装载每个 QML 页面组件：缺主题键、缺 import 或语法错误都会当场失败。"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication

from tests.support.qml_test_host import QmlTestHost
from presentation.qt.quick.theme import quick_theme
from tests.ui.test_quick_restyle_forms import (
    DiscoveryFormStub,
    PowerFormStub,
    RackFormStub,
    TestFormStub,
    WelcomeFormStub,
)


class QuickSurfaceLoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.theme = quick_theme()
        self.hosts = []
        self.addCleanup(self.release_hosts)

    def release_hosts(self):
        for host in self.hosts:
            host.close()
            host.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def load(self, name, form):
        host = QmlTestHost()
        self.hosts.append(host)
        host.resize(1280, 820)
        host.load_component(name, {"form": form, "theme": self.theme})
        for _ in range(10):
            self.app.processEvents()
        self.assertEqual(host.status(), QQuickWidget.Status.Ready, host.errors())
        self.assertIsNotNone(host.rootObject())
        return host, host.rootObject()

    def test_every_page_component_loads_with_the_shared_theme(self):
        pages = (
            ("Welcome.qml", WelcomeFormStub()),
            ("DeviceDiscovery.qml", DiscoveryFormStub()),
            ("RackOverview.qml", RackFormStub()),
            ("PowerConfigurationForm.qml", PowerFormStub()),
            ("TestConfigurationForm.qml", TestFormStub()),
        )
        for name, form in pages:
            with self.subTest(qml=name):
                host, root = self.load(name, form)
                self.assertEqual(root.property("width"), 1280)


if __name__ == "__main__":
    unittest.main()
