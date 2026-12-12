"""QML 侧的主题视图：把 ``presentation.qt.theme`` 与各页面里已定的尺寸、时长
翻译成 QML 能直接使用的数值。

样式表（QSS）用 ``pt`` / ``px`` 字符串描述外观，QML 的 ``font.pointSize``、``radius``
与 ``duration`` 却只接受数值。如果每个 QML 组件各自写 ``28``、``14`` 或 ``700``，
两个入口（``launcher.py`` 的窗口与 ``--quick-preview`` 的独立窗口）就会慢慢漂移——
这正是独立 QML 窗口与 Widgets 窗口“画面和动效相差很多”的来源。

因此 QML 只从一张字典取外观数值：:func:`quick_theme` 返回原有 :data:`TOKENS`，再补上

- 字号（``fontPageTitle`` / ``fontReadout`` …）：从 ``TOKENS`` 的 ``font_*`` 令牌解析成
  磅值，与样式表里写的 ``28pt`` 是同一个数；
- 圆角（``radiusCard`` / ``radiusSoft`` / ``radiusControl``）：取 ``CARD_RADIUS`` 等常量；
- 版面尺寸（``cardWidth`` / ``cardHeight`` / ``rackTileWidth`` / ``powerCardWidth`` …）：
  与 ``device_cards``、``rack_overview_page``、``power_card_paint`` 的常量同值，
  卡片、格位、九宫格因此与 Widgets 同尺寸；
- 动效时长（``motionStageMs`` / ``motionBreathMs`` / ``motionDealFlyMs`` …）：取
  ``theme`` 的 ``MOTION_*`` 常量与各动效模块的时长，两个入口共用同一条时间轴。

``presentation.qt.device_cards``、``scan_card``、``scan_card_scene``、``welcome_page``、
``action_button`` 的可复用常量在这里直接引用；``rack_overview_page`` 与
``power_card_paint`` 的尺寸是界面私有的（``_DESIGN_WIDTH`` 之类），因此在本模块里以同名值
登记，并由 ``tests/ui/test_quick_theme.py`` 与 Widgets 侧逐项比对，任何一侧改动都会让比对失败。

组件只读 ``theme.<名字>``，不再写第二套数字，也不再做 ``parseFloat`` 字符串换算。
"""

from __future__ import annotations

from ..action_button import GLOW_MARGIN as _ACTION_GLOW_MARGIN
from ..action_button import LIFT_DURATION as _ACTION_LIFT_DURATION
from ..action_button import PILL_HEIGHT as _ACTION_PILL_HEIGHT
from ..action_button import PILL_PADDING_X as _ACTION_PILL_PADDING_X
from ..action_button import FILL_DURATION as _ACTION_FILL_DURATION
from ..action_button import _POINT_SIZE as _ACTION_POINT_SIZE
from ..card_deal_scene import (
    DEAL_ARC_LIFT,
    DEAL_FLY_MS,
    DEAL_SETTLE_MS,
    DEAL_STAGGER_MS,
    DEAL_START_ANGLE,
    DEAL_START_SCALE,
    FLIP_MS,
    FLIP_STAGGER_MS,
    RETURN_FLIP_MS,
    RETURN_FLIP_STAGGER_MS,
    RETURN_FLY_MS,
    RETURN_FLY_STAGGER_MS,
)
from ..instrument_card_model import (
    CARD_ADDRESS_HEIGHT,
    CARD_BORDER_WIDTH,
    CARD_CODE_HEIGHT,
    CARD_CONTENT_MARGINS,
    CARD_CONTENT_SPACING,
    CARD_HEIGHT,
    CARD_MIN_WIDTH,
    CARD_PICTURE_HEIGHT,
    CARD_PICTURE_MARGIN,
    CARD_PICTURE_MUTED_OPACITY,
    CARD_WIDTH,
)
from .. import photon_card
from ..power_card_model import (
    POWER_CARD_HEIGHT,
    POWER_CARD_RADIUS,
    POWER_CARD_WIDTH,
)
from ..scan_card import (
    BACKDROP_MARGIN_X,
    BACKDROP_MARGIN_Y,
    HOVER_DURATION,
    SCAN_CARD_HEADROOM,
)
from ..scan_card_scene import (
    CARD_EDGE_WIDTH,
    WAIT_CYCLE_MS,
    WAIT_FAN_MS,
    WAIT_FAN_PIVOT,
    WAIT_FAN_STAGGER_MS,
    WAIT_FAN_STEP_DEG,
    WAIT_HOLD_MS,
    WAIT_PAUSE_MS,
    WAIT_RIPPLE_LIFT,
    WAIT_RIPPLE_MS,
    WAIT_RIPPLE_STAGGER_MS,
    WAIT_STACK_CARDS,
    WAIT_STACK_HEIGHT,
    WAIT_STACK_WIDTH,
)
from ..theme import (
    CARD_RADIUS,
    MOTION_BREATH_MS,
    MOTION_COMPLETE_MS,
    MOTION_DATA_MS,
    MOTION_REVEAL_MS,
    MOTION_SLIDE_PX,
    MOTION_STAGE_MS,
    PAGE_CONTENT_MAX_WIDTH,
    SOFT_CARD_RADIUS,
    TOKENS,
)
from ..welcome_page import (
    ARROW_GLYPH_HEIGHT,
    ARROW_SIZE,
    CONTENT_GAP,
    FILL_DURATION,
    FOREGROUND_DURATION,
    LOAD_LINK_POINT_SIZE,
    MODE_BUTTON_POINT_SIZE,
    PILL_HEIGHT,
    PILL_PADDING_X,
    REFERENCE_SIZE,
    SCALE_MAX,
    SCALE_MIN,
    SHADOW_ALPHA,
    SHADOW_LAYERS,
    SHADOW_MARGIN,
    SHADOW_OFFSET,
    SHADOW_SPREAD,
    SUBTITLE_POINT_SIZE,
    TITLE_POINT_SIZE,
)

__all__ = ["quick_theme", "point_size", "DERIVED_KEY_SUFFIXES"]

# ---- 与 Widgets 侧逐项同源的版面常量 ---------------------------------
#: 仪器排布页的设计画布：与 ``rack_overview_page._DESIGN_WIDTH`` / ``_DESIGN_HEIGHT`` 同值。
RACK_DESIGN_WIDTH = 1120.0
RACK_DESIGN_HEIGHT = 664.0
#: 托盘 / 架位卡片：与 ``rack_overview_page._TILE_*`` 同值。
RACK_TILE_WIDTH = 170.0
RACK_TILE_HEIGHT = 80.0
RACK_TILE_GAP = 22.0
#: 3×3 架位九宫格：列 / 行数、纵向间距、托盘顶与格位顶与 Widgets 同值。
RACK_SLOT_COLUMNS = 3
RACK_SLOT_ROWS = 3
RACK_SLOT_COUNT = 9
RACK_SLOT_VERTICAL_GAP = 12.0
RACK_TRAY_TOP = 44.0
RACK_GRID_TOP = 44.0 + 80.0 + 26.0
#: 入场时整组上滑的起点与两段时长：``rack_overview_page._TRANSITION_MS`` / ``_FINISH_MS``。
RACK_GROUP_SLIDE = 664.0 - (44.0 + 80.0 + 26.0) + 24.0
RACK_TRANSITION_MS = 700
RACK_FINISH_MS = 260
#: 排布页入场结束后标题行的淡入时长（``rack_overview_page._HEADER_FADE_IN_MS``）。
RACK_HEADER_FADE_IN_MS = 160
#: 电源页卡片展开与标题/导航淡入（``power_card_morph._MORPH_MS`` /
#: ``power_configuration_page._INTRO_FADE_MS``）。
POWER_CARD_MORPH_MS = 520
POWER_INTRO_FADE_MS = 180
#: 左右仪器卡片的外边距：与 ``rack_overview_page._CARD_MARGIN`` 同值。
RACK_CARD_MARGIN = 24.0

#: 电源通道卡片：与 ``power_card_model.POWER_CARD_*`` 同值；间距与 ``power_card_wall._CARD_GAP``
#: 同值，卡片墙按三列排布。
POWER_CARD_GAP = 22.0
POWER_CARD_COLUMNS = 3
#: 电源卡片内部的半张卡布局（``power_card_paint`` 的卡面几何，在这里以同名值登记，
#: 由 ``tests/ui/test_quick_power_card.py`` 与 Widgets 侧逐项比对）：
#: 通道色块内缩 5、中央白缝 10、色块圆角 10，内容左右内边距 14。
POWER_PANEL_INSET = 5.0
POWER_PANEL_GAP = 10.0
POWER_PANEL_RADIUS = 10.0
POWER_PADDING = 14.0
#: 角色滚筒 84×40 贴在本通道外侧上角（内缩 12），``Cal.`` 贴向卡面中央 36×22，
#: 与滚筒同一条中线（间距 8）。
POWER_SELECTOR_WIDTH = 84.0
POWER_SELECTOR_HEIGHT = 40.0
POWER_SELECTOR_TOP = 12.0
POWER_SELECTOR_INSET_X = 12.0
POWER_SELECTOR_RADIUS = 11.0
POWER_CALIBRATION_WIDTH = 36.0
POWER_CALIBRATION_HEIGHT = 22.0
POWER_CALIBRATION_GAP = 8.0
POWER_CALIBRATION_RADIUS = 11.0
#: 设备码铭牌：顶部正中 148×46，压住左右两半的分界线。
POWER_TITLE_WIDTH = 148.0
POWER_TITLE_HEIGHT = 46.0
POWER_TITLE_TOP = 8.0
#: 工作值 / 保护 / 顺序三行的位置与行高（与 ``power_card_paint._GRID_TOP`` 等常量同值）。
POWER_GRID_TOP = 72.0
POWER_ROW_HEIGHT = 34.0
POWER_BOX_HEIGHT = 30.0
POWER_LABEL_WIDTH = 24.0
POWER_LABEL_GAP = 4.0
POWER_CELL_GAP = 10.0
POWER_PROTECTION_GAP = 0.0
POWER_PROTECTION_ROW_HEIGHT = 26.0
POWER_PROTECTION_SETTING_GAP = 16.0
POWER_SETTING_ROW_HEIGHT = 30.0
POWER_SETTING_BOX_HEIGHT = 28.0
POWER_INDICATOR_SIZE = 14.0

#: 卡片行高：``instrument_card_model.card_caption_height()`` / ``_status_line_height()`` 的字体
#: 度量结果。两者都要 QGuiApplication 才能算，因此模块导入阶段不能调用——这里登记
#: 同值常量，由 ``tests/ui/test_quick_card_rows.py`` 在应用就绪后与 Widgets 逐项比对。
CARD_CAPTION_HEIGHT = 14
CARD_STATUS_LINE_HEIGHT = 11
#: 页面标题行高：``QLabel[role=pageTitle]`` 的 sizeHint 就是字体一行高（28pt 的
#: ``Microsoft YaHei UI`` 是 47px）。同样不能在导入阶段算字体度量，登记同值常量并由
#: ``tests/ui/test_quick_theme.py`` 在应用就绪后与 Widgets 比对。
PAGE_TITLE_LINE_HEIGHT = 47

#: 卡片形的变与卡片墙共用的时轴：排布页入场 700ms、电源卡片形变 520ms。
MOTION_CARD_INTRO_MS = RACK_TRANSITION_MS
MOTION_MORPH_MS = 520

#: 主题字典里由本模块补上的键（颜色之外的数值），``tests/ui`` 用它核对两边同源。
DERIVED_KEY_SUFFIXES = (
    "fontPageTitle", "fontTitle", "fontSection", "fontBody", "fontBase", "fontSmall",
    "fontField", "fontCardName", "fontCode", "fontCardAddress", "fontReadout",
    "fontMonitorValue",
    "radiusCard", "radiusSoft", "radiusControl",
    "motionRevealMs", "motionDataMs", "motionStageMs", "motionCompleteMs",
    "motionBreathMs", "motionSlidePx", "motionCardIntroMs", "motionMorphMs",
    "motionDealFlyMs", "motionDealStaggerMs", "motionDealSettleMs",
    "motionDealArcLift", "motionDealStartScale", "motionDealStartAngle",
    "motionFlipMs", "motionFlipStaggerMs", "motionReturnFlipMs",
    "motionReturnFlipStaggerMs", "motionReturnFlyMs", "motionReturnFlyStaggerMs",
    "motionWelcomeFillMs", "motionWelcomeForegroundMs", "motionScanHoverMs",
    "motionWaitFanMs", "motionWaitFanStaggerMs", "motionWaitHoldMs",
    "motionWaitPauseMs", "motionWaitRippleMs", "motionWaitRippleStaggerMs",
    "motionWaitRippleLift", "motionWaitCycleMs",
    "cardWidth", "cardHeight", "cardMinWidth", "cardBorderWidth",
    "cardCodeHeight", "cardPictureHeight", "cardPictureMargin",
    "cardPictureMutedOpacity", "cardContentMarginLeft", "cardContentMarginTop",
    "cardContentMarginRight", "cardContentMarginBottom", "cardContentSpacing",
    "cardCaptionHeight", "cardAddressHeight", "cardStatusLineHeight",
    "pageTitleLineHeight",
    "scanCardHeadroom", "scanBackdropMarginX", "scanBackdropMarginY",
    "scanCardEdgeWidth", "waitStackWidth", "waitStackHeight", "waitStackCards",
    "waitFanStepDeg", "waitFanPivot",
    "rackDesignWidth", "rackDesignHeight", "rackTileWidth", "rackTileHeight",
    "rackTileGap", "rackTrayTop", "rackGridTop", "rackGroupSlide",
    "rackTransitionMs", "rackFinishMs", "rackHeaderFadeInMs",
    "powerCardMorphMs", "powerIntroFadeMs", "rackCardMargin",
    "rackTraySceneLeft", "rackTraySceneTop", "rackTraySceneHeight", "rackGridLeft",
    "rackCardTop", "rackChainY", "rackChainLeft", "rackChainRight",
    "rackAmplifierWidth", "rackAmplifierHeight", "rackArrowWidth",
    "rackArrowHeight", "rackArrowTop", "rackAmplifierPointSize",
    "powerCardWidth", "powerCardHeight", "powerCardRadius", "powerCardGap",
    "powerCardColumns",
    "powerPanelInset", "powerPanelGap", "powerPanelRadius", "powerPadding",
    "powerSelectorWidth", "powerSelectorHeight", "powerSelectorTop",
    "powerSelectorInsetX", "powerSelectorRadius",
    "powerCalibrationWidth", "powerCalibrationHeight", "powerCalibrationGap",
    "powerCalibrationRadius",
    "powerTitleWidth", "powerTitleHeight", "powerTitleTop",
    "powerGridTop", "powerRowHeight", "powerBoxHeight", "powerLabelWidth",
    "powerLabelGap", "powerCellGap", "powerProtectionGap",
    "powerProtectionRowHeight", "powerProtectionSettingGap",
    "powerSettingRowHeight", "powerSettingBoxHeight", "powerIndicatorSize",
    "powerHalfWidth", "powerCellWidth", "powerBoxWidth", "powerSettingTop",
    "photonFaceStart", "photonFaceEnd", "photonEdge", "photonAccent",
    "photonAccentBlue", "photonIndigo", "photonViolet", "photonBlobSize",
    "photonCornerStroke", "photonParticleSize", "photonParticleTravel",
    "photonParticlePeriodMs",
    "welcomeReferenceWidth", "welcomeReferenceHeight", "welcomeScaleMin",
    "welcomeScaleMax", "welcomeTitlePointSize", "welcomeSubtitlePointSize",
    "welcomeModePointSize", "welcomeLoadPointSize", "welcomePillHeight",
    "welcomePillPaddingX", "welcomeContentGap", "welcomeArrowSize",
    "welcomeArrowGlyphHeight", "welcomeShadowMargin", "welcomeShadowOffset",
    "welcomeShadowSpread", "welcomeShadowLayers", "welcomeShadowAlpha",
    "actionPillHeight", "actionPillPaddingX", "actionGlowMargin",
    "actionPointSize", "motionActionFillMs", "motionActionLiftMs",
)


def point_size(token: str) -> float:
    """把 ``"9.5pt"`` 这样的字号令牌解析成磅值（QML ``font.pointSize`` 用）。"""
    raw = str(TOKENS[token]).strip()
    if not raw.endswith("pt"):
        raise ValueError(f"字号令牌 {token}={raw!r} 不以 pt 为单位")
    return float(raw[: -len("pt")])


def quick_theme() -> dict:
    """返回 QML 组件使用的完整主题字典（颜色令牌 + 数值化的字号 / 圆角 / 尺寸 / 动效）。"""
    return {
        **TOKENS,
        "contentWidth": PAGE_CONTENT_MAX_WIDTH,
        "fontPageTitle": point_size("font_page_title"),
        "fontTitle": point_size("font_title"),
        "fontSection": point_size("font_section"),
        "fontBody": point_size("font_body"),
        "fontBase": point_size("font_base"),
        "fontSmall": point_size("font_small"),
        "fontField": point_size("font_field"),
        "fontCardName": point_size("font_card_name"),
        "fontCode": point_size("font_code"),
        "fontCardAddress": point_size("font_card_address"),
        "fontReadout": point_size("font_readout"),
        "fontMonitorValue": point_size("font_monitor_value"),
        "radiusCard": float(CARD_RADIUS),
        "radiusSoft": float(SOFT_CARD_RADIUS),
        "radiusControl": float(str(TOKENS["radius_control"]).removesuffix("px")),
        # ---- 动效 -----------------------------------------------------------
        "motionRevealMs": MOTION_REVEAL_MS,
        "motionDataMs": MOTION_DATA_MS,
        "motionStageMs": MOTION_STAGE_MS,
        "motionCompleteMs": MOTION_COMPLETE_MS,
        "motionBreathMs": MOTION_BREATH_MS,
        "motionSlidePx": MOTION_SLIDE_PX,
        "motionCardIntroMs": MOTION_CARD_INTRO_MS,
        "motionMorphMs": MOTION_MORPH_MS,
        "motionDealFlyMs": DEAL_FLY_MS,
        "motionDealStaggerMs": DEAL_STAGGER_MS,
        "motionDealSettleMs": DEAL_SETTLE_MS,
        "motionDealArcLift": DEAL_ARC_LIFT,
        "motionDealStartScale": DEAL_START_SCALE,
        "motionDealStartAngle": DEAL_START_ANGLE,
        "motionFlipMs": FLIP_MS,
        "motionFlipStaggerMs": FLIP_STAGGER_MS,
        "motionReturnFlipMs": RETURN_FLIP_MS,
        "motionReturnFlipStaggerMs": RETURN_FLIP_STAGGER_MS,
        "motionReturnFlyMs": RETURN_FLY_MS,
        "motionReturnFlyStaggerMs": RETURN_FLY_STAGGER_MS,
        "motionWelcomeFillMs": FILL_DURATION,
        "motionWelcomeForegroundMs": FOREGROUND_DURATION,
        "motionScanHoverMs": HOVER_DURATION,
        "motionWaitFanMs": WAIT_FAN_MS,
        "motionWaitFanStaggerMs": WAIT_FAN_STAGGER_MS,
        "motionWaitHoldMs": WAIT_HOLD_MS,
        "motionWaitPauseMs": WAIT_PAUSE_MS,
        "motionWaitRippleMs": WAIT_RIPPLE_MS,
        "motionWaitRippleStaggerMs": WAIT_RIPPLE_STAGGER_MS,
        "motionWaitRippleLift": WAIT_RIPPLE_LIFT,
        #: 一整轮等待动画的时长：QML 的牌堆按它循环推进 ``elapsedMs``。
        "motionWaitCycleMs": WAIT_CYCLE_MS,
        # ---- 设备卡片（发现页与排布页共用同一份卡片资产） -------------------
        "cardWidth": CARD_WIDTH,
        "cardHeight": CARD_HEIGHT,
        "cardMinWidth": CARD_MIN_WIDTH,
        "cardBorderWidth": CARD_BORDER_WIDTH,
        "cardCodeHeight": CARD_CODE_HEIGHT,
        "cardPictureHeight": CARD_PICTURE_HEIGHT,
        "cardPictureMargin": CARD_PICTURE_MARGIN,
        "cardPictureMutedOpacity": CARD_PICTURE_MUTED_OPACITY,
        "cardContentMarginLeft": CARD_CONTENT_MARGINS[0],
        "cardContentMarginTop": CARD_CONTENT_MARGINS[1],
        "cardContentMarginRight": CARD_CONTENT_MARGINS[2],
        "cardContentMarginBottom": CARD_CONTENT_MARGINS[3],
        "cardContentSpacing": CARD_CONTENT_SPACING,
        #: 卡片行高：字体度量结果见本模块顶部的 ``CARD_CAPTION_HEIGHT`` 说明。
        "cardCaptionHeight": CARD_CAPTION_HEIGHT,
        "cardAddressHeight": CARD_ADDRESS_HEIGHT,
        "cardStatusLineHeight": CARD_STATUS_LINE_HEIGHT,
        #: 页面标题那一行的高度（见 ``PAGE_TITLE_LINE_HEIGHT``）。
        "pageTitleLineHeight": PAGE_TITLE_LINE_HEIGHT,
        # ---- “查找设备”卡片与等待牌堆 --------------------------------------
        "scanCardHeadroom": SCAN_CARD_HEADROOM,
        "scanBackdropMarginX": BACKDROP_MARGIN_X,
        "scanBackdropMarginY": BACKDROP_MARGIN_Y,
        "scanCardEdgeWidth": CARD_EDGE_WIDTH,
        "waitStackWidth": WAIT_STACK_WIDTH,
        "waitStackHeight": WAIT_STACK_HEIGHT,
        "waitStackCards": WAIT_STACK_CARDS,
        "waitFanStepDeg": WAIT_FAN_STEP_DEG,
        "waitFanPivot": WAIT_FAN_PIVOT,
        # ---- 仪器排布页 -----------------------------------------------------
        "rackDesignWidth": RACK_DESIGN_WIDTH,
        "rackDesignHeight": RACK_DESIGN_HEIGHT,
        "rackTileWidth": RACK_TILE_WIDTH,
        "rackTileHeight": RACK_TILE_HEIGHT,
        "rackTileGap": RACK_TILE_GAP,
        "rackSlotColumns": RACK_SLOT_COLUMNS,
        "rackSlotRows": RACK_SLOT_ROWS,
        "rackSlotCount": RACK_SLOT_COUNT,
        "rackSlotVerticalGap": RACK_SLOT_VERTICAL_GAP,
        "rackTrayTop": RACK_TRAY_TOP,
        "rackGridTop": RACK_GRID_TOP,
        "rackGroupSlide": RACK_GROUP_SLIDE,
        "rackTransitionMs": RACK_TRANSITION_MS,
        "rackFinishMs": RACK_FINISH_MS,
        "rackHeaderFadeInMs": RACK_HEADER_FADE_IN_MS,
        "powerCardMorphMs": POWER_CARD_MORPH_MS,
        "powerIntroFadeMs": POWER_INTRO_FADE_MS,
        "rackCardMargin": RACK_CARD_MARGIN,
        #: 顶部电源托盘与左右仪器卡片的相对位置（设计画布里直接量得）。
        "rackTraySceneLeft": 8.0,
        "rackTraySceneTop": 40.0,
        "rackTraySceneHeight": 110.0,
        "rackGridLeft": (RACK_DESIGN_WIDTH - RACK_SLOT_COLUMNS * RACK_TILE_WIDTH
                         - (RACK_SLOT_COLUMNS - 1) * RACK_TILE_GAP) / 2.0,
        "rackCardTop": RACK_DESIGN_HEIGHT - 8.0 - CARD_HEIGHT,
        "rackChainY": RACK_DESIGN_HEIGHT - 8.0 - CARD_HEIGHT + CARD_HEIGHT / 2.0,
        "rackChainLeft": RACK_CARD_MARGIN + CARD_WIDTH,
        "rackChainRight": RACK_DESIGN_WIDTH - RACK_CARD_MARGIN - CARD_WIDTH,
        "rackAmplifierWidth": 88.0,
        "rackAmplifierHeight": 86.0,
        "rackAmplifierPointSize": 13.0,
        "rackArrowWidth": 34.0,
        "rackArrowHeight": 40.0,
        "rackArrowTop": (RACK_GRID_TOP + RACK_SLOT_ROWS * RACK_TILE_HEIGHT
                         + (RACK_SLOT_ROWS - 1) * RACK_SLOT_VERTICAL_GAP + 16.0),
        # ---- 电源通道卡片 ---------------------------------------------------
        "powerCardWidth": POWER_CARD_WIDTH,
        "powerCardHeight": POWER_CARD_HEIGHT,
        "powerCardRadius": POWER_CARD_RADIUS,
        "powerCardGap": POWER_CARD_GAP,
        "powerCardColumns": POWER_CARD_COLUMNS,
        #: 卡片内部几何：与 ``power_card`` 的布局常量逐项同值。
        "powerPanelInset": POWER_PANEL_INSET,
        "powerPanelGap": POWER_PANEL_GAP,
        "powerPanelRadius": POWER_PANEL_RADIUS,
        "powerPadding": POWER_PADDING,
        "powerSelectorWidth": POWER_SELECTOR_WIDTH,
        "powerSelectorHeight": POWER_SELECTOR_HEIGHT,
        "powerSelectorTop": POWER_SELECTOR_TOP,
        "powerSelectorInsetX": POWER_SELECTOR_INSET_X,
        "powerSelectorRadius": POWER_SELECTOR_RADIUS,
        "powerCalibrationWidth": POWER_CALIBRATION_WIDTH,
        "powerCalibrationHeight": POWER_CALIBRATION_HEIGHT,
        "powerCalibrationGap": POWER_CALIBRATION_GAP,
        "powerCalibrationRadius": POWER_CALIBRATION_RADIUS,
        "powerTitleWidth": POWER_TITLE_WIDTH,
        "powerTitleHeight": POWER_TITLE_HEIGHT,
        "powerTitleTop": POWER_TITLE_TOP,
        "powerGridTop": POWER_GRID_TOP,
        "powerRowHeight": POWER_ROW_HEIGHT,
        "powerBoxHeight": POWER_BOX_HEIGHT,
        "powerLabelWidth": POWER_LABEL_WIDTH,
        "powerLabelGap": POWER_LABEL_GAP,
        "powerCellGap": POWER_CELL_GAP,
        "powerProtectionGap": POWER_PROTECTION_GAP,
        "powerProtectionRowHeight": POWER_PROTECTION_ROW_HEIGHT,
        "powerProtectionSettingGap": POWER_PROTECTION_SETTING_GAP,
        "powerSettingRowHeight": POWER_SETTING_ROW_HEIGHT,
        "powerSettingBoxHeight": POWER_SETTING_BOX_HEIGHT,
        "powerIndicatorSize": POWER_INDICATOR_SIZE,
        #: 每半张卡的宽度与两列工作值的格子：由上面那些常量推出，QML 里不再重算。
        "powerHalfWidth": POWER_CARD_WIDTH / 2.0,
        "powerCellWidth": (POWER_CARD_WIDTH / 2.0 - 2.0 * POWER_PADDING
                           - POWER_CELL_GAP) / 2.0,
        "powerBoxWidth": ((POWER_CARD_WIDTH / 2.0 - 2.0 * POWER_PADDING
                           - POWER_CELL_GAP) / 2.0) - POWER_LABEL_WIDTH
                         - POWER_LABEL_GAP,
        "powerSettingTop": (POWER_GRID_TOP + POWER_ROW_HEIGHT
                            + POWER_PROTECTION_GAP + POWER_PROTECTION_ROW_HEIGHT
                            + POWER_PROTECTION_SETTING_GAP),
        # ---- 光子卡面（查找设备卡片 / 等待牌堆 / 发牌牌背共用的深色资产） ----
        "photonFaceStart": photon_card.FACE_START.name(),
        "photonFaceEnd": photon_card.FACE_END.name(),
        "photonEdge": photon_card.EDGE.name(),
        "photonAccent": photon_card.ACCENT.name(),
        "photonAccentBlue": photon_card.ACCENT_BLUE.name(),
        "photonIndigo": photon_card.INDIGO.name(),
        "photonViolet": photon_card.VIOLET.name(),
        "photonBlobSize": photon_card.BLOB_SIZE,
        "photonCornerStroke": photon_card.CORNER_STROKE,
        "photonParticleSize": photon_card.PARTICLE_SIZE,
        "photonParticleTravel": photon_card.PARTICLE_TRAVEL,
        "photonParticlePeriodMs": photon_card.PARTICLE_PERIOD_MS,
        # ---- 欢迎页（版式基准与模式按钮） -----------------------------------
        "welcomeReferenceWidth": REFERENCE_SIZE.width(),
        "welcomeReferenceHeight": REFERENCE_SIZE.height(),
        "welcomeScaleMin": SCALE_MIN,
        "welcomeScaleMax": SCALE_MAX,
        "welcomeTitlePointSize": TITLE_POINT_SIZE,
        "welcomeSubtitlePointSize": SUBTITLE_POINT_SIZE,
        "welcomeModePointSize": MODE_BUTTON_POINT_SIZE,
        "welcomeLoadPointSize": LOAD_LINK_POINT_SIZE,
        "welcomePillHeight": PILL_HEIGHT,
        "welcomePillPaddingX": PILL_PADDING_X,
        "welcomeContentGap": CONTENT_GAP,
        "welcomeArrowSize": ARROW_SIZE,
        "welcomeArrowGlyphHeight": ARROW_GLYPH_HEIGHT,
        "welcomeShadowMargin": SHADOW_MARGIN,
        "welcomeShadowOffset": SHADOW_OFFSET,
        "welcomeShadowSpread": SHADOW_SPREAD,
        "welcomeShadowLayers": SHADOW_LAYERS,
        "welcomeShadowAlpha": SHADOW_ALPHA,
        # ---- 页面主操作胶囊按钮（发现页动作行） -----------------------------
        "actionPillHeight": _ACTION_PILL_HEIGHT,
        "actionPillPaddingX": _ACTION_PILL_PADDING_X,
        "actionGlowMargin": _ACTION_GLOW_MARGIN,
        "actionPointSize": _ACTION_POINT_SIZE,
        "motionActionFillMs": _ACTION_FILL_DURATION,
        "motionActionLiftMs": _ACTION_LIFT_DURATION,
    }
