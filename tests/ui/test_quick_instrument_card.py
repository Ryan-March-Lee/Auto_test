"""QML device card uses the shared card model and asset geometry."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication

from presentation.qt.instrument_card_model import (
    CARD_CODE_HEIGHT,
    CARD_CONTENT_MARGINS,
    CARD_CONTENT_SPACING,
    CARD_HEIGHT,
    CARD_PICTURE_HEIGHT,
    CARD_WIDTH,
)
from tests.support.qml_test_host import QmlTestHost
from presentation.qt.quick.theme import quick_theme
from tests.support.qt_cleanup import destroy_widgets


class QuickInstrumentCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def create(self, **properties):
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        host.resize(CARD_WIDTH + 40, CARD_HEIGHT + 40)
        host.load_component("DiscoveryDeviceCard.qml", properties)
        self.app.processEvents()
        self.assertEqual(host.status(), QQuickWidget.Status.Ready, host.errors())
        return host, host.rootObject()

    def test_card_uses_the_shared_card_size(self):
        _, root = self.create(code="105462")
        self.assertEqual(root.property("implicitWidth"), CARD_WIDTH)
        self.assertEqual(root.property("implicitHeight"), CARD_HEIGHT)

    def test_card_scales_without_changing_its_geometry_ratios(self):
        _, root = self.create(code="105462", cardScale=0.84)
        self.assertAlmostEqual(root.property("implicitWidth"), CARD_WIDTH * 0.84)
        self.assertAlmostEqual(root.property("implicitHeight"), CARD_HEIGHT * 0.84)

    def test_placeholder_shows_when_no_picture_is_given(self):
        host, root = self.create(code="N9020A", status="未登记")
        self.assertEqual(root.property("status"), "未登记")
        self.assertEqual(root.property("picture").toString(), "")
        self.assertFalse(host.grab().isNull())

    def test_picture_url_keeps_the_asset_reference(self):
        from PySide6.QtCore import QUrl

        picture = QUrl.fromLocalFile(
            os.path.join(os.path.dirname(__file__), "..", "..", "assets",
                         "instrument_pic", "DC_source.png")
        )
        _, root = self.create(code="DP8B1519", picture=picture)
        self.assertEqual(root.property("picture").toString(), picture.toString())


if __name__ == "__main__":
    unittest.main()
