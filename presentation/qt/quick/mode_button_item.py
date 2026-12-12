"""在 QML 里按 Widgets 的同一份绘制代码画欢迎页模式按钮。

Widgets 的 ``welcome_page.ModeChoiceButton`` 是整块自绘的：投影、胶囊、扫入的圆形色块、
白描边、文字与箭头都由 ``presentation.qt.welcome_paint.paint_mode_button`` 依次画出，
数值由 ``QVariantAnimation`` 推进。QML 原先用 ``Canvas`` 手工重画同一段画面，两套绘法
各有自己的细节（例如按钮高度按字号走、Canvas 的取整与坐标不同），画面与动效就会慢慢
分开。

这里把“怎么画”交回同一份绘制代码：一个 ``QQuickPaintedItem`` 直接调用
``paint_mode_button``，尺寸也取 ``mode_button_size`` 的同一条公式。QML 只负责布局、
鼠标与键盘，并把 ``sweep`` / ``foreground`` 两个进度传进来。
"""

from __future__ import annotations

from PySide6.QtCore import Property, QRectF
from PySide6.QtGui import QPainter
from PySide6.QtQuick import QQuickPaintedItem

from ..welcome_paint import mode_button_size, paint_mode_button

__all__ = ["ModeButtonPaintedItem"]


class ModeButtonPaintedItem(QQuickPaintedItem):
    """一枚模式按钮的画面：尺寸、字宽与绘制全部取自 ``welcome_paint``。

    ``text`` 与 ``layoutScale`` 决定控件尺寸（与 Widgets 的 ``sizeHint`` 同一个函数）；
    ``sweep`` / ``foreground`` 是两条动效轴上的进度（0..1），由 QML 的动画推进后写进来；
    ``pressed`` / ``focusVisible`` 对应按下的底色与键盘焦点框。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._text = ""
        self._scale = 1.0
        self._sweep = 0.0
        self._foreground = 0.0
        self._pressed = False
        self._focus_visible = False
        self.setAntialiasing(True)
        self._apply_size()

    # ---- 属性 ---------------------------------------------------------------

    def _apply_size(self) -> None:
        """按钮尺寸与 Widgets 的 ``sizeHint`` 同一条公式（含投影留白）。"""
        size = mode_button_size(self._text, self._scale)
        self.setImplicitSize(size.width(), size.height())

    @Property(str, notify=None)
    def text(self) -> str:
        return self._text

    @text.setter
    def text(self, value: str) -> None:
        value = str(value)
        if value == self._text:
            return
        self._text = value
        self._apply_size()
        self.update()

    @Property(float, notify=None)
    def layoutScale(self) -> float:
        return self._scale

    @layoutScale.setter
    def layoutScale(self, value: float) -> None:
        value = max(0.1, float(value))
        if value == self._scale:
            return
        self._scale = value
        self._apply_size()
        self.update()

    @Property(float, notify=None)
    def sweep(self) -> float:
        return self._sweep

    @sweep.setter
    def sweep(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if value == self._sweep:
            return
        self._sweep = value
        self.update()

    @Property(float, notify=None)
    def foreground(self) -> float:
        return self._foreground

    @foreground.setter
    def foreground(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if value == self._foreground:
            return
        self._foreground = value
        self.update()

    @Property(bool, notify=None)
    def pressed(self) -> bool:
        return self._pressed

    @pressed.setter
    def pressed(self, value: bool) -> None:
        value = bool(value)
        if value == self._pressed:
            return
        self._pressed = value
        self.update()

    @Property(bool, notify=None)
    def focusVisible(self) -> bool:
        return self._focus_visible

    @focusVisible.setter
    def focusVisible(self, value: bool) -> None:
        value = bool(value)
        if value == self._focus_visible:
            return
        self._focus_visible = value
        self.update()

    # ---- 绘制 ---------------------------------------------------------------

    def paint(self, painter: QPainter) -> None:
        """整块交给 ``welcome_paint.paint_mode_button``：与 Widgets 同一份绘制结果。"""
        paint_mode_button(
            painter,
            QRectF(self.contentsBoundingRect()),
            self._text,
            scale=self._scale,
            sweep=self._sweep,
            foreground=self._foreground,
            pressed=self._pressed,
            focus_visible=self._focus_visible,
        )
