"""QML 主题字典与新增组件的装载核对。"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication

from tests.support.qml_test_host import QmlTestHost
from presentation.qt.quick.theme import DERIVED_KEY_SUFFIXES, quick_theme
from tests.support.qt_cleanup import destroy_widgets

#: 主题里必须是数字（参与版面计算）的键；颜色值仍是字符串。
_NUMERIC_KEYS = tuple(
    key for key in DERIVED_KEY_SUFFIXES if not key.startswith("photon")
)


class QuickComponentLoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def load(self, name, properties):
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        host.load_component(name, properties)
        self.app.processEvents()
        self.assertEqual(host.status(), QQuickWidget.Status.Ready, host.errors())
        self.assertIsNotNone(host.rootObject())
        return host, host.rootObject()

    def test_action_pill_loads_with_injected_theme(self):
        host, root = self.load("ActionPill.qml", {"text": "下一步"})
        self.assertGreater(root.property("implicitWidth"), 0)
        self.assertGreater(root.property("implicitHeight"), 0)
        self.assertEqual(root.property("text"), "下一步")

    def test_photon_card_loads_with_injected_theme(self):
        host, root = self.load("PhotonCard.qml", {"particlePhase": 0.4})
        root.setProperty("width", 190)
        root.setProperty("height", 252)
        self.app.processEvents()
        self.assertAlmostEqual(root.property("particlePhase"), 0.4, places=4)
        self.assertEqual(root.property("width"), 190)

    def test_theme_keys_stay_numeric_for_layout_math(self):
        theme = quick_theme()
        for key in _NUMERIC_KEYS:
            self.assertIn(key, theme)
            self.assertIsInstance(theme[key], (int, float), key)


if __name__ == "__main__":
    unittest.main()
