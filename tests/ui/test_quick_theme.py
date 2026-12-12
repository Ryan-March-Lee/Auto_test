"""QML 主题视图与 Widgets 参照常量的同源核对。"""

import unittest

from presentation.qt import instrument_card_model, rack_overview_page, scan_card, scan_card_scene
from presentation.qt import welcome_page, action_button, card_deal_scene
from presentation.qt import power_card, power_card_wall
from presentation.qt.quick import theme as quick_theme_module
from presentation.qt.quick.theme import DERIVED_KEY_SUFFIXES, quick_theme


class QuickThemeTests(unittest.TestCase):
    def theme(self):
        return quick_theme()

    def test_derived_keys_are_all_present_and_numeric(self):
        theme = self.theme()
        for key in DERIVED_KEY_SUFFIXES:
            self.assertIn(key, theme)
        for key in ("cardWidth", "cardHeight", "rackTileWidth", "powerCardWidth",
                    "welcomePillHeight", "motionDealFlyMs", "actionPillHeight"):
            self.assertIsInstance(theme[key], (int, float), key)

    def test_colour_tokens_are_preserved_verbatim(self):
        from presentation.qt.theme import TOKENS

        theme = self.theme()
        for name, value in TOKENS.items():
            self.assertEqual(theme[name], value, name)

    def test_card_geometry_matches_device_cards(self):
        theme = self.theme()
        self.assertEqual(theme["cardWidth"], instrument_card_model.CARD_WIDTH)
        self.assertEqual(theme["cardHeight"], instrument_card_model.CARD_HEIGHT)
        self.assertEqual(theme["cardMinWidth"], instrument_card_model.CARD_MIN_WIDTH)
        self.assertEqual(theme["cardBorderWidth"], instrument_card_model.CARD_BORDER_WIDTH)
        self.assertEqual(theme["cardCodeHeight"], instrument_card_model.CARD_CODE_HEIGHT)
        self.assertEqual(theme["cardPictureHeight"], instrument_card_model.CARD_PICTURE_HEIGHT)
        self.assertEqual(theme["cardPictureMargin"], instrument_card_model.CARD_PICTURE_MARGIN)
        self.assertEqual(theme["cardPictureMutedOpacity"],
                         instrument_card_model.CARD_PICTURE_MUTED_OPACITY)
        self.assertEqual(
            (theme["cardContentMarginLeft"], theme["cardContentMarginTop"],
             theme["cardContentMarginRight"], theme["cardContentMarginBottom"]),
            instrument_card_model.CARD_CONTENT_MARGINS,
        )
        self.assertEqual(theme["cardContentSpacing"], instrument_card_model.CARD_CONTENT_SPACING)

    def test_scan_card_geometry_and_motion_match_scan_card_module(self):
        theme = self.theme()
        self.assertEqual(theme["scanCardHeadroom"], scan_card.SCAN_CARD_HEADROOM)
        self.assertEqual(theme["scanCardEdgeWidth"], scan_card_scene.CARD_EDGE_WIDTH)
        self.assertEqual(theme["waitStackWidth"], scan_card_scene.WAIT_STACK_WIDTH)
        self.assertEqual(theme["waitStackHeight"], scan_card_scene.WAIT_STACK_HEIGHT)
        self.assertEqual(theme["waitStackCards"], scan_card_scene.WAIT_STACK_CARDS)
        self.assertEqual(theme["waitFanStepDeg"], scan_card_scene.WAIT_FAN_STEP_DEG)
        self.assertEqual(theme["waitFanPivot"], scan_card_scene.WAIT_FAN_PIVOT)
        self.assertEqual(theme["motionWaitFanMs"], scan_card_scene.WAIT_FAN_MS)
        self.assertEqual(theme["motionWaitHoldMs"], scan_card_scene.WAIT_HOLD_MS)
        self.assertEqual(theme["motionWaitPauseMs"], scan_card_scene.WAIT_PAUSE_MS)
        self.assertEqual(theme["motionScanHoverMs"], scan_card.HOVER_DURATION)

    def test_welcome_geometry_and_motion_match_welcome_page(self):
        theme = self.theme()
        self.assertEqual(theme["welcomeReferenceWidth"],
                         welcome_page.REFERENCE_SIZE.width())
        self.assertEqual(theme["welcomeReferenceHeight"],
                         welcome_page.REFERENCE_SIZE.height())
        self.assertAlmostEqual(theme["welcomeScaleMin"], welcome_page.SCALE_MIN)
        self.assertAlmostEqual(theme["welcomeScaleMax"], welcome_page.SCALE_MAX)
        self.assertAlmostEqual(theme["welcomeTitlePointSize"],
                               welcome_page.TITLE_POINT_SIZE)
        self.assertAlmostEqual(theme["welcomeSubtitlePointSize"],
                               welcome_page.SUBTITLE_POINT_SIZE)
        self.assertAlmostEqual(theme["welcomeModePointSize"],
                               welcome_page.MODE_BUTTON_POINT_SIZE)
        self.assertAlmostEqual(theme["welcomeLoadPointSize"],
                               welcome_page.LOAD_LINK_POINT_SIZE)
        self.assertAlmostEqual(theme["welcomePillHeight"], welcome_page.PILL_HEIGHT)
        self.assertAlmostEqual(theme["welcomePillPaddingX"],
                               welcome_page.PILL_PADDING_X)
        self.assertAlmostEqual(theme["welcomeContentGap"],
                               welcome_page.CONTENT_GAP)
        self.assertAlmostEqual(theme["welcomeArrowSize"], welcome_page.ARROW_SIZE)
        self.assertAlmostEqual(theme["welcomeArrowGlyphHeight"],
                               welcome_page.ARROW_GLYPH_HEIGHT)
        self.assertAlmostEqual(theme["welcomeShadowMargin"],
                               welcome_page.SHADOW_MARGIN)
        self.assertAlmostEqual(theme["welcomeShadowOffset"],
                               welcome_page.SHADOW_OFFSET)
        self.assertAlmostEqual(theme["welcomeShadowSpread"],
                               welcome_page.SHADOW_SPREAD)
        self.assertEqual(theme["welcomeShadowLayers"],
                         welcome_page.SHADOW_LAYERS)
        self.assertEqual(theme["welcomeShadowAlpha"],
                         welcome_page.SHADOW_ALPHA)
        self.assertEqual(theme["motionWelcomeFillMs"], welcome_page.FILL_DURATION)
        self.assertEqual(theme["motionWelcomeForegroundMs"],
                         welcome_page.FOREGROUND_DURATION)

    def test_action_button_geometry_matches_action_button_module(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["actionPillHeight"], action_button.PILL_HEIGHT)
        self.assertAlmostEqual(theme["actionPillPaddingX"],
                               action_button.PILL_PADDING_X)
        self.assertAlmostEqual(theme["actionGlowMargin"],
                               action_button.GLOW_MARGIN)
        self.assertAlmostEqual(theme["actionPointSize"],
                               action_button._POINT_SIZE)
        self.assertEqual(theme["motionActionFillMs"], action_button.FILL_DURATION)
        self.assertEqual(theme["motionActionLiftMs"], action_button.LIFT_DURATION)

    def test_card_deal_motion_matches_card_deal_scene(self):
        theme = self.theme()
        self.assertEqual(theme["motionDealFlyMs"],
                         card_deal_scene.DEAL_FLY_MS)
        self.assertEqual(theme["motionDealStaggerMs"],
                         card_deal_scene.DEAL_STAGGER_MS)
        self.assertEqual(theme["motionFlipMs"], card_deal_scene.FLIP_MS)
        self.assertEqual(theme["motionFlipStaggerMs"],
                         card_deal_scene.FLIP_STAGGER_MS)
        self.assertEqual(theme["motionReturnFlyMs"],
                         card_deal_scene.RETURN_FLY_MS)

    def test_rack_geometry_matches_rack_overview_page(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["rackDesignWidth"],
                               rack_overview_page._DESIGN_WIDTH)
        self.assertAlmostEqual(theme["rackDesignHeight"],
                               rack_overview_page._DESIGN_HEIGHT)
        self.assertAlmostEqual(theme["rackTileWidth"],
                               rack_overview_page._TILE_WIDTH)
        self.assertAlmostEqual(theme["rackTileHeight"],
                               rack_overview_page._TILE_HEIGHT)
        self.assertAlmostEqual(theme["rackTileGap"],
                               rack_overview_page._TILE_GAP)
        self.assertAlmostEqual(theme["rackTrayTop"],
                               rack_overview_page._TRAY_TOP)
        self.assertAlmostEqual(theme["rackGridTop"],
                               rack_overview_page._GRID_TOP)
        self.assertAlmostEqual(theme["rackGroupSlide"],
                               rack_overview_page._GROUP_SLIDE)
        self.assertAlmostEqual(theme["rackCardMargin"],
                               rack_overview_page._CARD_MARGIN)
        self.assertEqual(theme["rackTransitionMs"],
                         rack_overview_page._TRANSITION_MS)
        self.assertEqual(theme["rackFinishMs"],
                         rack_overview_page._FINISH_MS)
        self.assertEqual(theme["rackSlotColumns"],
                         rack_overview_page._SLOT_COLUMNS)
        self.assertEqual(theme["rackSlotRows"], rack_overview_page._SLOT_ROWS)
        self.assertEqual(theme["rackSlotCount"], rack_overview_page._SLOT_COUNT)
        self.assertAlmostEqual(theme["rackSlotVerticalGap"],
                               rack_overview_page._SLOT_V_GAP)

    def test_rack_scene_coordinates_match_rack_overview_page(self):
        theme = self.theme()
        self.assertAlmostEqual(theme["rackGridLeft"],
                               rack_overview_page._GRID_LEFT)
        self.assertAlmostEqual(theme["rackCardTop"],
                               rack_overview_page._CARD_TOP)
        self.assertAlmostEqual(theme["rackChainY"],
                               rack_overview_page._CHAIN_Y)
        self.assertAlmostEqual(theme["rackChainLeft"],
                               rack_overview_page._CHAIN_LEFT)
        self.assertAlmostEqual(theme["rackChainRight"],
                               rack_overview_page._CHAIN_RIGHT)
        self.assertAlmostEqual(theme["rackAmplifierWidth"],
                               rack_overview_page._AMP_WIDTH)
        self.assertAlmostEqual(theme["rackAmplifierHeight"],
                               rack_overview_page._AMP_HEIGHT)
        self.assertAlmostEqual(theme["rackArrowWidth"],
                               rack_overview_page._ARROW_WIDTH)
        self.assertAlmostEqual(theme["rackArrowHeight"],
                               rack_overview_page._ARROW_HEIGHT)
        self.assertAlmostEqual(theme["rackArrowTop"],
                               rack_overview_page._ARROW_TOP)

    def test_power_card_geometry_matches_power_card_modules(self):
        theme = self.theme()
        self.assertEqual(theme["powerCardWidth"],
                         power_card.POWER_CARD_WIDTH)
        self.assertEqual(theme["powerCardHeight"],
                         power_card.POWER_CARD_HEIGHT)
        self.assertAlmostEqual(theme["powerCardRadius"],
                               power_card.POWER_CARD_RADIUS)
        self.assertAlmostEqual(theme["powerCardGap"],
                               power_card_wall._CARD_GAP)
        self.assertEqual(theme["powerCardColumns"],
                         power_card_wall._SLOT_COLUMNS)

    def test_motion_constants_come_from_theme_module(self):
        from presentation.qt import theme as widgets_theme

        theme = self.theme()
        self.assertEqual(theme["motionRevealMs"],
                         widgets_theme.MOTION_REVEAL_MS)
        self.assertEqual(theme["motionDataMs"], widgets_theme.MOTION_DATA_MS)
        self.assertEqual(theme["motionStageMs"], widgets_theme.MOTION_STAGE_MS)
        self.assertEqual(theme["motionCompleteMs"],
                         widgets_theme.MOTION_COMPLETE_MS)
        self.assertEqual(theme["motionBreathMs"],
                         widgets_theme.MOTION_BREATH_MS)
        self.assertEqual(theme["motionSlidePx"], widgets_theme.MOTION_SLIDE_PX)

    def test_motion_card_intro_matches_the_rack_transition(self):
        theme = self.theme()
        self.assertEqual(theme["motionCardIntroMs"],
                         rack_overview_page._TRANSITION_MS)

    def test_configuration_motion_matches_the_page_implementations(self):
        from presentation.qt import power_card_morph, power_configuration_page

        theme = self.theme()
        self.assertEqual(theme["rackHeaderFadeInMs"],
                         rack_overview_page._HEADER_FADE_IN_MS)
        self.assertEqual(theme["powerCardMorphMs"],
                         power_card_morph._MORPH_MS)
        self.assertEqual(theme["powerIntroFadeMs"],
                         power_configuration_page._INTRO_FADE_MS)

    def test_page_title_line_height_matches_the_widgets_font_metrics(self):
        """页面标题行高 = 28pt 页面标题那一行的字体度量（Widgets 的 ``QLabel`` sizeHint）。

        字体度量取决于装了哪些字体：这里临时装上捕获脚本用的那份微软雅黑，量完立刻
        移除，既得到真实环境（47px）的结果，也不影响同进程里其它用例的字体。
        """
        import os

        from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF, QGuiApplication

        from presentation.qt.theme import FONT_FAMILIES, TOKENS

        if QGuiApplication.instance() is None:
            QGuiApplication(["-platform", "offscreen"])
        font_path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                                 "Fonts", "msyh.ttc")
        if not os.path.isfile(font_path):
            self.skipTest("系统里没有 Microsoft YaHei，无法比对标题行高")
        identifiers = [QFontDatabase.addApplicationFont(font_path)]
        try:
            font = QFont()
            font.setFamilies(list(FONT_FAMILIES))
            font.setPointSizeF(float(str(TOKENS["font_page_title"]).removesuffix("pt")))
            font.setWeight(QFont.Weight.Bold)
            self.assertEqual(self.theme()["pageTitleLineHeight"],
                             int(QFontMetricsF(font).height()))
        finally:
            for identifier in identifiers:
                QFontDatabase.removeApplicationFont(identifier)

    def test_point_size_rejects_non_pt_tokens(self):
        with self.assertRaises(ValueError):
            quick_theme_module.point_size("radius_control")


if __name__ == "__main__":
    unittest.main()
