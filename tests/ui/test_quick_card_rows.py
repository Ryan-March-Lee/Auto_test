"""Device card row heights must come from ``instrument_card_model``, not from QML literals."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtGui import QGuiApplication

from presentation.qt import instrument_card_model
from presentation.qt.quick.theme import quick_theme


class CardRowPlanTests(unittest.TestCase):
    """QML 卡片每一行的高度与 Widgets 的行计划同源。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def test_row_heights_match_the_widgets_row_plan(self):
        theme = quick_theme()
        data = instrument_card_model.InstrumentCardData(
            heading="DP8B1519",
            code="DP8B1519",
            model="DP832A",
            role="电源",
            role_key="power_supply",
            address="192.168.1.102",
        )
        plan = instrument_card_model.card_row_plan(data)
        self.assertEqual(theme["cardCodeHeight"], int(plan.code.height()))
        self.assertEqual(theme["cardPictureHeight"], int(plan.picture.height()))
        self.assertEqual(theme["cardCaptionHeight"], int(plan.caption.height()))
        self.assertEqual(theme["cardAddressHeight"], int(plan.address.height()))
        self.assertEqual(theme["cardContentSpacing"],
                         instrument_card_model.CARD_CONTENT_SPACING)

    def test_row_heights_match_the_caption_and_address_constants(self):
        theme = quick_theme()
        self.assertEqual(theme["cardCaptionHeight"],
                         instrument_card_model.card_caption_height())
        self.assertEqual(theme["cardAddressHeight"],
                         instrument_card_model.CARD_ADDRESS_HEIGHT)
        self.assertEqual(theme["cardStatusLineHeight"],
                         instrument_card_model._status_line_height())

    def test_status_row_borrows_height_from_the_picture_row(self):
        theme = quick_theme()
        data = instrument_card_model.InstrumentCardData(
            heading="N9020A",
            code="MY51234567",
            status="未登记 · 不能应用",
            address="192.168.1.150",
        )
        plan = instrument_card_model.card_row_plan(data)
        self.assertGreater(int(plan.status.height()), 0)
        self.assertLess(int(plan.picture.height()),
                        theme["cardPictureHeight"])


if __name__ == "__main__":
    unittest.main()
