"""把页面主操作胶囊与描边胶囊画成 ``QQuickPaintedItem``：与 Widgets 同一份画法。

Widgets 的 :class:`presentation.qt.action_button.AnimatedActionButton` 与
:class:`~presentation.qt.action_button.OutlineActionButton` 在 ``paintEvent`` 里自绘：
投影、胶囊、从中心展开的圆形色块（**用胶囊轮廓裁**，因此色块落在圆角里）、随填充变宽的
外圈光晕、被色块扫过转白的文字、键盘焦点框。

QML 侧原先用 ``Rectangle`` 拼这套外观，但 ``Rectangle`` 的 ``clip`` 只按矩形裁，圆形色块
会溢出到圆角外面（基线里“下一步”可用时是一块带硬直边的蓝方块，Widgets 是圆角胶囊）。
声明式组件没有等价的“按路径裁剪”，因此这里把整块绘制搬进 ``QQuickPaintedItem``：
属性只有状态（文字、可用、填充进度、上浮、按下、焦点、是否描边层级），画法与 Widgets
逐项相同，两个入口因此逐像素一致。

组件仍然只读主题令牌里的颜色，尺寸公式也与 ``action_button.sizeHint`` 同一条；几何、
时长与颜色辅助统一取自 :mod:`presentation.qt.action_button_style`。
"""

from __future__ import annotations

from PySide6.QtCore import Property, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtQml import qmlRegisterType
from PySide6.QtQuick import QQuickPaintedItem

from ..action_button_style import (
    GLOW_MARGIN,
    LIFT_OFFSET,
    OUTLINE_WIDTH,
    PILL_HEIGHT,
    PILL_PADDING_X,
    POINT_SIZE,
    PRESS_SCALE,
    RING_WIDTH_ACTIVE,
    RING_WIDTH_IDLE,
    mix,
    with_alpha,
)
from ..theme import FONT_FAMILIES, TOKENS

__all__ = ["ACTION_URI", "ActionPillPainted", "register_action_type"]

#: QML 模块名与版本：组件里写 ``import ParityAction 1.0``。
ACTION_URI = "ParityAction"
_action_registered = False


class ActionPillPainted(QQuickPaintedItem):
    """一枚胶囊按钮的画面：状态由属性给，画法与 Widgets 自绘按钮相同。"""

    def __init__(self, parent=None) -> None:  # noqa: ANN001 - QML 构造
        super().__init__(parent)
        self._text = ""
        self._enabled = True
        self._fill = 0.0
        self._lift = 0.0
        self._pressed = False
        self._focus = False
        self._outline = False
        self._font = QFont()
        self._font.setFamilies(list(FONT_FAMILIES))
        self._font.setPointSizeF(POINT_SIZE)
        self._font.setWeight(QFont.DemiBold)
        self.setAntialiasing(True)
        self.setOpaquePainting(False)
        self._apply_metrics()

    # ---- 属性 -------------------------------------------------------------

    def _apply_metrics(self) -> None:
        """按 Widgets 的 ``sizeHint`` 同一条公式给出隐式尺寸（含四边光晕留白）。"""
        text_width = QFontMetricsF(self._font).horizontalAdvance(self.text_)
        self.setImplicitWidth(
            round(text_width + 2.0 * PILL_PADDING_X + 2.0 * GLOW_MARGIN)
        )
        self.setImplicitHeight(round(PILL_HEIGHT + 2.0 * GLOW_MARGIN))
        self.update()

    @Property(str, notify=None)
    def text_(self) -> str:
        return self._text

    @text_.setter
    def text_(self, value: str) -> None:
        value = str(value)
        if value != self._text:
            self._text = value
            self._apply_metrics()

    @Property(bool, notify=None)
    def enabled_(self) -> bool:
        return self._enabled

    @enabled_.setter
    def enabled_(self, value: bool) -> None:
        value = bool(value)
        if value != self._enabled:
            self._enabled = value
            self.update()

    @Property(float, notify=None)
    def fill(self) -> float:
        return self._fill

    @fill.setter
    def fill(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if value != self._fill:
            self._fill = value
            self.update()

    @Property(float, notify=None)
    def lift(self) -> float:
        return self._lift

    @lift.setter
    def lift(self, value: float) -> None:
        value = max(0.0, float(value))
        if value != self._lift:
            self._lift = value
            self.update()

    @Property(bool, notify=None)
    def pressed(self) -> bool:
        return self._pressed

    @pressed.setter
    def pressed(self, value: bool) -> None:
        value = bool(value)
        if value != self._pressed:
            self._pressed = value
            self.update()

    @Property(bool, notify=None)
    def focusVisible(self) -> bool:
        return self._focus

    @focusVisible.setter
    def focusVisible(self, value: bool) -> None:
        value = bool(value)
        if value != self._focus:
            self._focus = value
            self.update()

    @Property(bool, notify=None)
    def outline(self) -> bool:
        return self._outline

    @outline.setter
    def outline(self, value: bool) -> None:
        value = bool(value)
        if value != self._outline:
            self._outline = value
            self.update()

    # ---- 绘制 -------------------------------------------------------------

    def _pill_rect(self) -> QRectF:
        """胶囊本体：四边留出光晕与投影的余地，悬停时整枚向上抬 ``LIFT_OFFSET``。"""
        pill = QRectF(self.contentsBoundingRect()).adjusted(
            GLOW_MARGIN, GLOW_MARGIN, -GLOW_MARGIN, -GLOW_MARGIN
        )
        pill.translate(0.0, -LIFT_OFFSET * self._lift)
        return pill

    def _fill_circle(self, pill: QRectF) -> QPainterPath:
        """当前圆形色块：从中心 10px 半径展开到足以盖住整枚胶囊。"""
        start_radius = 10.0
        target_radius = (
            (pill.width() ** 2 + pill.height() ** 2) ** 0.5 / 2.0 + 2.0
        )
        radius = start_radius + (target_radius - start_radius) * self._fill
        circle = QPainterPath()
        circle.addEllipse(pill.center(), radius, radius)
        return circle

    def _fill_opacity(self) -> float:
        """圆形填充的可见度：前五分之一就淡到满，形状仍慢慢铺开。"""
        return min(1.0, 0.5 + 2.5 * self._fill)

    def _paint_shadow(self, painter: QPainter, pill: QRectF) -> None:
        """上浮时胶囊底下的一层柔影：越浮越高，影子越往下、越散。"""
        if not self._enabled or self._lift <= 0.01:
            return
        radius = pill.height() / 2.0
        offset = 2.0 + 3.0 * self._lift
        shadow_color = QColor(TOKENS["tooltip_bg"])
        painter.setPen(Qt.NoPen)
        for spread, alpha in ((4.0, 9), (2.5, 13), (1.0, 17)):
            tone = QColor(shadow_color)
            tone.setAlpha(round(alpha * self._lift))
            painter.setBrush(tone)
            shadow = pill.translated(0.0, offset).adjusted(
                -spread, -spread, spread, spread
            )
            painter.drawRoundedRect(shadow, radius + spread, radius + spread)

    def _paint_ring(self, painter: QPainter, pill: QRectF) -> None:
        """胶囊外圈：不可用是细灰边，可用后随填充长成蓝色光晕。"""
        if self._enabled:
            width = RING_WIDTH_IDLE + (
                RING_WIDTH_ACTIVE - RING_WIDTH_IDLE
            ) * self._fill
            color = mix(
                with_alpha(QColor(TOKENS["primary"]), 0.22),
                with_alpha(QColor(TOKENS["primary"]), 0.42),
                self._fill,
            )
        else:
            width = RING_WIDTH_IDLE
            color = QColor(TOKENS["border"])
        ring = pill.adjusted(-width / 2.0, -width / 2.0, width / 2.0, width / 2.0)
        painter.setPen(QPen(color, width))
        painter.setBrush(Qt.NoBrush)
        radius = ring.height() / 2.0
        painter.drawRoundedRect(ring, radius, radius)

    def _paint_outline(self, painter: QPainter, pill: QRectF) -> None:
        """描边胶囊的 2px 边框：可用是正文黑，不可用是灰色边框令牌。"""
        color = QColor(
            TOKENS["text"] if self._enabled else TOKENS["border_strong"]
        )
        ring = pill.adjusted(
            -OUTLINE_WIDTH / 2.0,
            -OUTLINE_WIDTH / 2.0,
            OUTLINE_WIDTH / 2.0,
            OUTLINE_WIDTH / 2.0,
        )
        painter.setPen(QPen(color, OUTLINE_WIDTH))
        painter.setBrush(Qt.NoBrush)
        radius = ring.height() / 2.0
        painter.drawRoundedRect(ring, radius, radius)

    def _paint_text(
        self, painter: QPainter, pill: QRectF, capsule: QPainterPath
    ) -> None:
        """文字：不可用是灰字；可用时压在色块上的部分转白，扫到哪儿白到哪儿。"""
        painter.setFont(self._font)
        if not self._enabled:
            painter.setPen(QColor(TOKENS["disabled_text"]))
            painter.drawText(pill, int(Qt.AlignCenter), self._text)
            return
        if self._outline:
            painter.setPen(QColor(TOKENS["text"]))
            painter.drawText(pill, int(Qt.AlignCenter), self._text)
            return

        painter.setPen(QColor(TOKENS["primary"]))
        painter.drawText(pill, int(Qt.AlignCenter), self._text)
        if self._fill <= 0.0:
            return
        swept = self._fill_circle(pill).intersected(capsule)
        painter.save()
        painter.setClipPath(swept)
        painter.setOpacity(self._fill_opacity())
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(pill, int(Qt.AlignCenter), self._text)
        painter.restore()

    def _paint_focus_ring(self, painter: QPainter, pill: QRectF) -> None:
        if not self._focus:
            return
        focus = pill.adjusted(
            -(RING_WIDTH_ACTIVE + 3.0),
            -(RING_WIDTH_ACTIVE + 3.0),
            RING_WIDTH_ACTIVE + 3.0,
            RING_WIDTH_ACTIVE + 3.0,
        )
        painter.setPen(QPen(QColor(TOKENS["primary"]), 2.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(focus, focus.height() / 2.0, focus.height() / 2.0)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return QSize(
            int(self.implicitWidth()) or 1, int(self.implicitHeight()) or 1
        )

    def paint(self, painter: QPainter) -> None:
        """投影 → 胶囊 → 圆形填充 → 外圈光晕 → 文字 → 焦点框。"""
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        pill = self._pill_rect()
        if pill.isEmpty():
            return
        if self._pressed and self._enabled and not self._outline:
            # 参考按钮的 ``:active { scale: 0.95 }``：围绕胶囊中心缩放，不动版面。
            painter.translate(pill.center())
            painter.scale(PRESS_SCALE, PRESS_SCALE)
            painter.translate(-pill.center())

        radius = pill.height() / 2.0
        capsule = QPainterPath()
        capsule.addRoundedRect(pill, radius, radius)

        self._paint_shadow(painter, pill)

        painter.setPen(Qt.NoPen)
        painter.setBrush(
            QColor(TOKENS["surface"])
            if (self._enabled or self._outline)
            else QColor(TOKENS["disabled_bg"])
        )
        painter.drawPath(capsule)

        if self._enabled and not self._outline and self._fill > 0.0:
            painter.save()
            painter.setClipPath(capsule)
            painter.setOpacity(self._fill_opacity())
            painter.setBrush(
                QColor(
                    TOKENS["primary_pressed"] if self._pressed else TOKENS["primary"]
                )
            )
            painter.drawPath(self._fill_circle(pill))
            painter.restore()

        if self._outline:
            self._paint_outline(painter, pill)
        else:
            self._paint_ring(painter, pill)
        self._paint_text(painter, pill, capsule)
        self._paint_focus_ring(painter, pill)


def register_action_type() -> None:
    """把胶囊按钮的绘制项注册给 QML；已注册过时什么也不做。"""
    global _action_registered
    if _action_registered:
        return
    qmlRegisterType(ActionPillPainted, ACTION_URI, 1, 0, "ActionPillPainted")
    _action_registered = True
