"""QML 侧的主题视图：把 ``presentation.qt.theme`` 的令牌翻译成 QML 能直接用到的数。

样式表（QSS）用 ``pt`` / ``px`` 字符串描述外观，QML 的 ``font.pointSize``、``radius``
与 ``duration`` 却只接受数值。如果每个 QML 组件各自写 ``28``、``14`` 或 ``700``，
两个入口（``launcher.py`` 的窗口与 ``--quick-preview`` 的独立窗口）就会慢慢漂移——
这正是独立 QML 窗口与 Widgets 窗口“画面和动效相差很多”的来源。

因此 QML 只从一张字典取外观数值：:func:`quick_theme` 返回原有 :data:`TOKENS`，再补上

- 字号（``fontPageTitle`` / ``fontReadout`` …）：从 ``TOKENS`` 的 ``font_*`` 令牌解析成
  磅值，与样式表里写的 ``28pt`` 是同一个数；
- 圆角（``radiusCard`` / ``radiusSoft`` / ``radiusControl``）：取 :data:`CARD_RADIUS` 等常量；
- 动效时长（``motionStageMs`` / ``motionBreathMs`` …）：取 :mod:`theme` 的 ``MOTION_*``
  常量，与阶段条、切页过渡用的是同一份时间轴。

QML 里因此不再出现 ``parseFloat(theme.font_small)`` 这种字符串换算，也不再自造字号。
"""

from __future__ import annotations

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

__all__ = ["quick_theme", "point_size"]

#: 主题字典里由本模块补上的键（颜色之外的数值），``tests/ui`` 用它核对两边同源。
DERIVED_KEY_SUFFIXES = (
    "fontPageTitle", "fontTitle", "fontSection", "fontBody", "fontBase", "fontSmall",
    "fontField", "fontCardName", "fontCode", "fontCardAddress", "fontReadout",
    "fontMonitorValue",
    "radiusCard", "radiusSoft", "radiusControl",
    "motionRevealMs", "motionDataMs", "motionStageMs", "motionCompleteMs",
    "motionBreathMs", "motionSlidePx", "motionCardIntroMs",
)


def point_size(token: str) -> float:
    """把 ``"9.5pt"`` 这样的字号令牌解析成磅值（QML ``font.pointSize`` 用）。"""
    raw = str(TOKENS[token]).strip()
    if not raw.endswith("pt"):
        raise ValueError(f"字号令牌 {token}={raw!r} 不是以 pt 为单位")
    return float(raw[: -len("pt")])


#: 卡片入场 / 卡片形变共用的时轴：与 ``rack_overview_page`` 的 700ms 整屏叙事、
#: ``power_card_morph`` 的 520ms 数值保持同档，QML 的入场不再自写一套时长。
MOTION_CARD_INTRO_MS = 700


def quick_theme() -> dict:
    """返回 QML 组件使用的完整主题字典（颜色令牌 + 数值化的字号 / 圆角 / 动效）。"""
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
        "motionRevealMs": MOTION_REVEAL_MS,
        "motionDataMs": MOTION_DATA_MS,
        "motionStageMs": MOTION_STAGE_MS,
        "motionCompleteMs": MOTION_COMPLETE_MS,
        "motionBreathMs": MOTION_BREATH_MS,
        "motionSlidePx": MOTION_SLIDE_PX,
        "motionCardIntroMs": MOTION_CARD_INTRO_MS,
    }
