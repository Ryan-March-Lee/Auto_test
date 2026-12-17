"""Power card geometry parity between shared constants and the QML theme keys."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtGui import QGuiApplication

from presentation.qt import power_card_model, power_card_paint
from presentation.qt.quick.theme import quick_theme


class QuickPowerCardTests(unittest.TestCase):
    """QML 电源卡片只读 ``theme.power*``，这些键必须与 ``power_card_paint`` 的布局同值。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def theme(self):
        return quick_theme()

    def test_panel_geometry_matches_power_card(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["powerPanelInset"], power_card_paint._PANEL_INSET)
        self.assertAlmostEqual(theme["powerPanelGap"], power_card_paint._PANEL_GAP)
        self.assertAlmostEqual(theme["powerPanelRadius"], power_card_paint._PANEL_RADIUS)
        self.assertAlmostEqual(theme["powerPadding"], power_card_paint._PADDING)

    def test_selector_and_calibration_geometry_matches_power_card(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["powerSelectorWidth"],
                               power_card_paint._SELECTOR_WIDTH)
        self.assertAlmostEqual(theme["powerSelectorHeight"],
                               power_card_paint._SELECTOR_HEIGHT)
        self.assertAlmostEqual(theme["powerSelectorTop"],
                               power_card_paint._SELECTOR_TOP)
        self.assertAlmostEqual(theme["powerSelectorInsetX"],
                               power_card_paint._SELECTOR_INSET_X)
        self.assertAlmostEqual(theme["powerSelectorRadius"],
                               power_card_paint._SELECTOR_RADIUS)
        self.assertAlmostEqual(theme["powerCalibrationWidth"],
                               power_card_paint._CALIBRATION_WIDTH)
        self.assertAlmostEqual(theme["powerCalibrationHeight"],
                               power_card_paint._CALIBRATION_HEIGHT)
        self.assertAlmostEqual(theme["powerCalibrationGap"],
                               power_card_paint._CALIBRATION_GAP)
        self.assertAlmostEqual(theme["powerCalibrationRadius"],
                               power_card_paint._CALIBRATION_RADIUS)

    def test_title_plate_matches_power_card(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["powerTitleWidth"], power_card_paint._TITLE_WIDTH)
        self.assertAlmostEqual(theme["powerTitleHeight"], power_card_paint._TITLE_HEIGHT)
        self.assertAlmostEqual(theme["powerTitleTop"], power_card_paint._TITLE_TOP)

    def test_value_rows_match_power_card(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["powerGridTop"], power_card_paint._GRID_TOP)
        self.assertAlmostEqual(theme["powerRowHeight"], power_card_paint._ROW_HEIGHT)
        self.assertAlmostEqual(theme["powerBoxHeight"], power_card_paint._BOX_HEIGHT)
        self.assertAlmostEqual(theme["powerLabelWidth"], power_card_paint._LABEL_WIDTH)
        self.assertAlmostEqual(theme["powerLabelGap"], power_card_paint._LABEL_GAP)
        self.assertAlmostEqual(theme["powerCellGap"], power_card_paint._CELL_GAP)
        self.assertAlmostEqual(theme["powerCellWidth"], power_card_paint._CELL_WIDTH)
        self.assertAlmostEqual(theme["powerBoxWidth"], power_card_paint._BOX_WIDTH)

    def test_protection_and_setting_rows_match_power_card(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["powerProtectionGap"],
                               power_card_paint._VALUE_PROTECTION_GAP)
        self.assertAlmostEqual(theme["powerProtectionRowHeight"],
                               power_card_paint._PROTECTION_ROW_HEIGHT)
        self.assertAlmostEqual(theme["powerProtectionSettingGap"],
                               power_card_paint._PROTECTION_SETTING_GAP)
        self.assertAlmostEqual(theme["powerSettingRowHeight"],
                               power_card_paint._SETTING_ROW_HEIGHT)
        self.assertAlmostEqual(theme["powerSettingBoxHeight"],
                               power_card_paint._SETTING_BOX_HEIGHT)
        self.assertAlmostEqual(theme["powerSettingTop"], power_card_paint._SETTING_TOP)
        self.assertAlmostEqual(theme["powerIndicatorSize"],
                               power_card_paint._INDICATOR_SIZE)

    def test_card_wall_geometry_matches_power_card_model(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["powerHalfWidth"],
                               power_card_model.POWER_CARD_WIDTH / 2.0)
        self.assertAlmostEqual(theme["powerCardGap"],
                               power_card_model.POWER_CARD_GAP)
        self.assertEqual(theme["powerCardColumns"],
                         power_card_model.POWER_CARD_COLUMNS)


if __name__ == "__main__":
    unittest.main()
