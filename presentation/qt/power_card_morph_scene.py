"""电源卡片展开场景：排布格位 → 电源配置通道卡片的共享绘制。

流程位置：Widgets 的 :class:`presentation.qt.power_card_morph.PowerCardMorphOverlay`
与 QML 的 ``PowerCardMorphPainted`` 共用这一份画法。每张卡片从它在排布页里的屏幕
位置出发，边移动到卡片墙上的最终格位、边展开成带黄蓝通道的通道卡片，其余区域保持
画布底色，最后淡出并交给页面真实的卡片墙。两张卡片的外接矩形来自同一个
:class:`PowerCardWall`，所以最后一帧与卡片墙的静止画面逐像素一致，不会在交接时跳一下。

只依赖 QtCore/QtGui、``theme`` 与 ``rack_paint``：不导入 QWidget，也不导入覆盖层宿主。
绘制函数的输入全部显式给出（条目、进度、画布边界），模块不持有控件状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

from .rack_paint import draw_pixmap as _draw_pixmap, lerp_rect as _lerp_rect
from .theme import CARD_RADIUS, TOKENS, card_code_font

__all__ = ["PowerCardMorphItem", "paint_power_card_morph"]

_CANVAS = QColor(TOKENS["canvas"])
_SURFACE = QColor(TOKENS["surface"])
_BORDER = QColor(TOKENS["border"])
_INK = QColor(TOKENS["text"])
_TEXT_INSET = 10.0


@dataclass(frozen=True)
class PowerCardMorphItem:
    """一张正在变形的电源卡：起点、终点、卡面位图与设备码。"""

    supply_id: str
    code: str
    start: QRectF
    target: QRectF
    pixmap: QPixmap


def _rounded(rect: QRectF, inset: float = 0.0) -> QPainterPath:
    adjusted = rect.adjusted(inset, inset, -inset, -inset)
    radius = max(1.0, CARD_RADIUS - inset)
    path = QPainterPath()
    path.addRoundedRect(adjusted, radius, radius)
    return path


def _elided(font: QFont, text: str, width: float) -> str:
    return QFontMetricsF(font).elidedText(text, Qt.ElideRight, max(1.0, width))


def _tile_opacity(progress: float) -> float:
    """卡片在前 60% 里淡出，卡片同时淡入。"""
    return max(0.0, 1.0 - min(1.0, progress / 0.6))


def _backdrop_opacity(progress: float) -> float:
    """画布底色到后 40% 才淡出，露出电源配置页本身。"""
    if progress <= 0.6:
        return 1.0
    return max(0.0, (1.0 - progress) / 0.4)


def _paint_tile(painter: QPainter, rect: QRectF, code: str, opacity: float) -> None:
    if opacity <= 0.001 or rect.isEmpty():
        return
    font = card_code_font()
    painter.save()
    painter.setOpacity(opacity)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.fillPath(_rounded(rect), _SURFACE)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(_BORDER, 1.0))
    painter.drawPath(_rounded(rect, 0.5))
    painter.setFont(font)
    painter.setPen(_INK)
    inner = rect.adjusted(_TEXT_INSET, 0.0, -_TEXT_INSET, 0.0)
    painter.drawText(
        inner,
        int(Qt.AlignCenter),
        _elided(font, code, inner.width()),
    )
    painter.restore()


def paint_power_card_morph(
    painter: QPainter,
    items: Iterable[PowerCardMorphItem],
    progress: float,
    bounds: QRectF,
) -> None:
    """把一次卡片展开画到 ``painter`` 上；Widgets 覆盖层与 QML 绘制项共用这一份。

    ``progress`` 是已经过 InOutCubic 缓动的时间进度（0..1）。画布底色只在前 60%
    盖住页面，后 40% 淡出；同一条进度上，收拢的电源格位淡出、真实通道卡片淡入，
    拉开的卡片因此是“从格位里长出来”的，而不是一张白底占位图在页面上滑。
    """
    items = list(items)
    if not items:
        return
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    backdrop = _backdrop_opacity(progress)
    if backdrop > 0.0:
        painter.save()
        painter.setOpacity(backdrop)
        painter.fillRect(bounds, _CANVAS)
        painter.restore()
    tile_opacity = _tile_opacity(progress)
    card_opacity = 1.0 - tile_opacity
    for item in items:
        rect = _lerp_rect(item.start, item.target, progress)
        _paint_tile(painter, rect, item.code, tile_opacity)
        if card_opacity > 0.001:
            painter.save()
            painter.setOpacity(card_opacity)
            _draw_pixmap(painter, item.pixmap, rect)
            painter.restore()
