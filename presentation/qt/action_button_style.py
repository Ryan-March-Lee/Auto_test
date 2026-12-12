"""动作按钮的共用样式：几何、动效常量与颜色辅助。

Widgets 的 :class:`~presentation.qt.action_button.AnimatedActionButton` /
:class:`~presentation.qt.action_button.OutlineActionButton` 在 ``paintEvent`` 里自绘，
QML 的 :class:`~presentation.qt.quick.action_pill_item.ActionPillPainted` 按同一套数值
重绘同一枚胶囊。两边如果各写一份 ``28``、``700`` 或颜色混合公式，独立 QML 窗口就会
慢慢和主窗口漂移；这里把数值与画法所需要的辅助集中一处，两个入口都从这里取。

本模块不导入 QtWidgets，也不导入任何按钮控件：``activation_curve`` 只造
``QEasingCurve``，``mix`` / ``with_alpha`` 只在 ``QColor`` 上做通道运算，因此
``quick/theme.py`` 读取这些令牌时不会把 QWidget 带进 QML 侧导入闭包。

按钮的点击、悬停、焦点事件与动画推进仍留在各自视图（``action_button.py`` 与
``action_pill_item.py``）。
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QPointF
from PySide6.QtGui import QColor

#: 胶囊本体与文字间距；控件四边另留 :data:`GLOW_MARGIN` 画光晕、上浮投影与按下缩放。
PILL_HEIGHT = 30.0
PILL_PADDING_X = 22.0

#: 光晕最宽 5px，上浮 2px，按下缩放留一点余量：四边各留 8px 才不会被控件边界裁掉。
GLOW_MARGIN = 8.0
LIFT_OFFSET = 2.0
PRESS_SCALE = 0.95

#: 参考按钮的 2px 细边与 5px 光晕；可用状态在两者之间随填充进度过渡。
RING_WIDTH_IDLE = 2.0
RING_WIDTH_ACTIVE = 5.0

#: 描边按钮（“全选”）的边框宽度：与主按钮静止时的外圈同宽，并排时轮廓一样粗。
OUTLINE_WIDTH = 2.0

#: 填充动画 0.8s，上浮 0.18s；参考按钮的 ``transition`` 是 0.6s / 0.8s，上浮是额外
#: 要求的轻量反馈，不跟着走满 0.6s。
FILL_DURATION = 800
LIFT_DURATION = 180

#: 按钮文字：主题正文略大半号、半粗，作为整页唯一的推进动作。
POINT_SIZE = 10.0


def activation_curve() -> QEasingCurve:
    """参考按钮的 ``cubic-bezier(0.23, 1, 0.320, 1)``：起步快、收尾缓。"""
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(
        QPointF(0.23, 1.0), QPointF(0.32, 1.0), QPointF(1.0, 1.0)
    )
    return curve


def mix(start: QColor, end: QColor, progress: float) -> QColor:
    """两色之间按进度取值；透明通道一起过渡。"""
    progress = max(0.0, min(1.0, progress))
    return QColor(
        round(start.red() + (end.red() - start.red()) * progress),
        round(start.green() + (end.green() - start.green()) * progress),
        round(start.blue() + (end.blue() - start.blue()) * progress),
        round(start.alpha() + (end.alpha() - start.alpha()) * progress),
    )


def with_alpha(color: QColor, ratio: float) -> QColor:
    """同一颜色换个透明度：外圈光晕由主色派生。"""
    faded = QColor(color)
    faded.setAlpha(round(255 * max(0.0, min(1.0, ratio))))
    return faded


__all__ = [
    "PILL_HEIGHT",
    "PILL_PADDING_X",
    "GLOW_MARGIN",
    "LIFT_OFFSET",
    "PRESS_SCALE",
    "RING_WIDTH_IDLE",
    "RING_WIDTH_ACTIVE",
    "OUTLINE_WIDTH",
    "FILL_DURATION",
    "LIFT_DURATION",
    "POINT_SIZE",
    "activation_curve",
    "mix",
    "with_alpha",
]
