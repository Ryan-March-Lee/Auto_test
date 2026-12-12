"""欢迎页共享绘制：尺寸令牌、模式按钮几何与像素绘制。

Widgets 的 :class:`~presentation.qt.welcome_page.ModeChoiceButton` 与 QML 的
:class:`~presentation.qt.quick.mode_button_item.ModeButtonPaintedItem` 都调用本模块的
:func:`paint_mode_button`，尺寸也取 :func:`mode_button_size` 的同一条公式；欢迎页的
尺寸基准（:data:`REFERENCE_SIZE` 等）同样由两端共用。本模块只依赖 QtCore/QtGui，
不导入 ``QtWidgets``，因此 QML 独立路径不引入控件宿主。
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
)

from .theme import FONT_FAMILIES, TOKENS

# ---- 随窗口缩放的版式基准 ----------------------------------------------------

#: 欢迎页按这个窗口尺寸设计排版，是 :data:`TITLE_POINT_SIZE` 等字号的基准：
#: 与主窗口的期望尺寸一致，大屏上全屏/最大化时正好是这个版面。
REFERENCE_SIZE = QSize(1600, 1000)
#: 缩放上下限：窗口化后字号不能小到读不清，超大屏上也不能把版心撑出画面。
SCALE_MIN = 0.6
SCALE_MAX = 1.5

#: 基准字号（缩放为 1 时的 pt 值）；实际字号 = 基准字号 × 当前缩放。
TITLE_POINT_SIZE = 56.0
SUBTITLE_POINT_SIZE = 13.0
MODE_BUTTON_POINT_SIZE = 13.0
#: 模式按钮下方的“加载配置”文字链接：比模式按钮更小，只作为次要入口。
LOAD_LINK_POINT_SIZE = 11.0


# ---- 模式按钮（自绘 + 悬停动效） --------------------------------------------

#: 胶囊本体尺寸与内容间距；这些都是缩放为 1 时的值，绘制时乘以控件的当前缩放。
#: 阴影另占用控件四边留白，见 :data:`SHADOW_MARGIN`（留白固定，阴影不随字号变）。
PILL_HEIGHT = 52
PILL_PADDING_X = 26
CONTENT_GAP = 12
ARROW_SIZE = 32
#: 箭头字形（16x19 视图框里的描边箭头）在当前控件里的高度。
ARROW_GLYPH_HEIGHT = 15

#: 投影画在控件矩形内部：Qt 不会给控件留出画阴影的空间，画到外面会被裁掉。
SHADOW_MARGIN = 18
SHADOW_OFFSET = 5
SHADOW_SPREAD = 12
SHADOW_LAYERS = 10
SHADOW_ALPHA = 4

#: 两段时间轴：色块扫入 700ms（原效果的 ``duration-700``），前景文字与箭头 300ms
#: （``duration-300``，线性缓动）。
FILL_DURATION = 700
FOREGROUND_DURATION = 300

#: 胶囊底色：``bg-gray-50`` 加 ``backdrop-blur-md`` 的近似——半透明白，压得住照片又不死白。
_PILL_FACE = QColor("#F9FAFB")
_PILL_FACE.setAlpha(236)
#: ``border-2 border-gray-50``：白描边，色块扫过后留下的一圈白边就是它。
_PILL_BORDER = QColor("#F9FAFB")
#: 圆形填充色 ``before:bg-emerald-500``。
_ACCENT = QColor(TOKENS["accent"])
_ACCENT_PRESSED = QColor(TOKENS["accent_pressed"])
#: 文字 ``hover:text-gray-50``：静止时沿用主题的主色深调，悬停转白。
_TEXT_REST = QColor(TOKENS["primary_pressed"])
_TEXT_HOVER = QColor("#F9FAFB")
#: 箭头 ``border-gray-700`` / ``group-hover:bg-gray-50`` / ``fill-gray-800``。
_ARROW_BORDER = QColor("#374151")
_ARROW_FACE = QColor("#F9FAFB")
_ARROW_GLYPH = QColor("#1F2937")


@lru_cache(maxsize=8)
def _mode_button_shadow_paths(
    pill: tuple[float, float, float, float],
) -> tuple[QPainterPath, ...]:
    """预算投影轮廓：一串由外向内收窄的形状，绘制时按由外到内叠半透明色即可。

    只在尺寸变化时算一次，动画每帧只画几个现成的路径。``pill`` 是胶囊矩形
    ``(x, y, width, height)``，因此 Widgets 控件与 QML 的绘制项可以共用同一份缓存。
    """
    x, y, width, height = pill
    if width <= 0.0 or height <= 0.0:
        return ()
    rect = QRectF(x, y, width, height)
    diameter = height
    silhouette = QPainterPath()
    silhouette.addRoundedRect(
        rect.translated(0.0, float(SHADOW_OFFSET)), diameter / 2.0, diameter / 2.0
    )
    paths: list[QPainterPath] = []
    for step in range(SHADOW_LAYERS):
        stroker = QPainterPathStroker()
        stroker.setWidth(2.0 * SHADOW_SPREAD * (step + 1) / SHADOW_LAYERS)
        paths.append(stroker.createStroke(silhouette).united(silhouette))
    return tuple(paths)


def mode_button_size(text: str, scale: float) -> QSize:
    """模式按钮的控件尺寸：胶囊 + 两侧投影留白，与 :class:`ModeChoiceButton` 同一条公式。

    Widgets 的 ``sizeHint`` 是 ``QSize(int(content) + 2*SHADOW_MARGIN,
    int(PILL_HEIGHT * scale) + 2*SHADOW_MARGIN)``；QML 的绘制项也按这个整数量取尺寸，
    两个入口的按钮因此逐像素同宽同高，四周留白也一致。
    """
    scale = max(0.1, float(scale))
    font = _mode_button_font(MODE_BUTTON_POINT_SIZE * scale)
    text_width = QFontMetricsF(font).horizontalAdvance(text)
    content = (
        2.0 * PILL_PADDING_X * scale
        + text_width
        + CONTENT_GAP * scale
        + ARROW_SIZE * scale
    )
    return QSize(
        int(content) + 2 * SHADOW_MARGIN,
        int(PILL_HEIGHT * scale) + 2 * SHADOW_MARGIN,
    )


def mode_button_text_width(text: str, scale: float) -> float:
    """模式按钮的文字宽度：按按钮自己的字体量，不取样式表覆盖过的控件字体。"""
    return QFontMetricsF(
        _mode_button_font(MODE_BUTTON_POINT_SIZE * max(0.1, float(scale)))
    ).horizontalAdvance(text)


def _mode_button_pill(rect: QRectF) -> QRectF:
    """胶囊本体在控件里的矩形：四边留出画投影的余地（Widgets 与 QML 共用的坐标）。"""
    return QRectF(rect).adjusted(
        SHADOW_MARGIN, SHADOW_MARGIN, -SHADOW_MARGIN, -SHADOW_MARGIN
    )


def _sweep_circle(pill: QRectF, progress: float) -> QPainterPath:
    """色块当前占据的圆形区域：与按钮等宽，静止时整个停在左边界外。"""
    center = QPointF(
        pill.left() - pill.width() / 2.0 + progress * pill.width(), pill.center().y()
    )
    reach = pill.width() * (1.0 + 0.5 * progress) / 2.0
    circle = QPainterPath()
    circle.addEllipse(center, reach, reach)
    return circle


def _paint_arrow_glyph(
    painter: QPainter, arrow: QRectF, progress: float, scale: float
) -> None:
    """描边圆在悬停时淡出为白底，箭头同时从 45° 转到 90°。"""
    if progress > 0.0:
        painter.setPen(Qt.NoPen)
        painter.setBrush(_with_alpha(_ARROW_FACE, progress))
        painter.drawEllipse(arrow)
    if progress < 1.0:
        painter.setPen(
            QPen(_with_alpha(_ARROW_BORDER, 1.0 - progress), max(1.0, scale))
        )
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(arrow.adjusted(0.5, 0.5, -0.5, -0.5))

    painter.save()
    painter.translate(arrow.center())
    painter.rotate(45.0 + 45.0 * progress)
    glyph_scale = ARROW_GLYPH_HEIGHT * scale / 19.0
    painter.scale(glyph_scale, glyph_scale)
    painter.translate(-8.0, -9.5)
    pen = QPen(_ARROW_GLYPH, 2.0)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(_arrow_glyph())
    painter.restore()


def paint_mode_button(
    painter: QPainter,
    rect: QRectF,
    text: str,
    *,
    scale: float,
    sweep: float,
    foreground: float,
    pressed: bool = False,
    focus_visible: bool = False,
    shadow_paths: Sequence[QPainterPath] | None = None,
) -> None:
    """画一枚欢迎页模式按钮：投影 → 胶囊底 → 扫入的圆形色块 → 白描边 → 文字与箭头。

    Widgets 的 :class:`ModeChoiceButton` 与 QML 的
    :class:`~presentation.qt.quick.mode_button_item.ModeButtonPaintedItem` 都调用这一个
    函数，因此两个入口的按钮是同一份绘制结果：同样的胶囊与投影尺寸、同样的色块扫过
    位置、同样的字宽与箭头。

    ``scale`` 是相对设计基准的缩放；``sweep`` / ``foreground`` 是色块与前景的两条进度
    （0..1）；``shadow_paths`` 可由调用方预先算好（见 :func:`_mode_button_shadow_paths`），
    省略时按 ``rect`` 现算。
    """
    scale = max(0.1, float(scale))
    progress = max(0.0, min(1.0, float(sweep)))
    foreground_progress = max(0.0, min(1.0, float(foreground)))

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)

    pill = _mode_button_pill(rect)
    radius = pill.height() / 2.0
    capsule = QPainterPath()
    capsule.addRoundedRect(pill, radius, radius)

    if shadow_paths is None:
        shadow_paths = _mode_button_shadow_paths(
            (pill.x(), pill.y(), pill.width(), pill.height())
        )
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(15, 23, 42, SHADOW_ALPHA))
    for silhouette in shadow_paths:
        painter.drawPath(silhouette)

    painter.setBrush(_PILL_FACE)
    painter.drawPath(capsule)

    if progress > 0.0:
        painter.save()
        painter.setClipPath(capsule)
        painter.setBrush(_ACCENT_PRESSED if pressed else _ACCENT)
        painter.drawPath(_sweep_circle(pill, progress))
        painter.restore()

    painter.setPen(QPen(_PILL_BORDER, 2.0 * scale))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(capsule)

    # 文字与箭头整组水平居中，按 ``gap`` 分开（原效果的 ``justify-center gap-2``）。
    text_width = mode_button_text_width(text, scale)
    gap = CONTENT_GAP * scale
    arrow_size = ARROW_SIZE * scale
    left = pill.center().x() - (text_width + gap + arrow_size) / 2.0
    # 量宽只给排版用，画字时右侧留一点余量，避免末字的右边距被矩形裁掉。
    text_rect = QRectF(left, pill.top(), text_width + 4.0, pill.height())
    flags = int(Qt.AlignLeft | Qt.AlignVCenter)
    font = _mode_button_font(MODE_BUTTON_POINT_SIZE * scale)

    painter.setFont(font)
    painter.setPen(_TEXT_REST)
    painter.drawText(text_rect, flags, text)
    if progress > 0.0:
        # 在色块扫过的地方把字重画成白色：字色始终跟着底色走，扫到哪儿白到哪儿。
        swept = _sweep_circle(pill, progress).intersected(capsule)
        painter.save()
        painter.setClipPath(swept)
        painter.setPen(_TEXT_HOVER)
        painter.drawText(text_rect, flags, text)
        painter.restore()

    arrow = QRectF(
        left + text_width + gap,
        pill.center().y() - arrow_size / 2.0,
        arrow_size,
        arrow_size,
    )
    _paint_arrow_glyph(painter, arrow, foreground_progress, scale)

    if focus_visible:
        ring = pill.adjusted(-3.0, -3.0, 3.0, 3.0)
        painter.setPen(QPen(QColor(TOKENS["primary"]), 2.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(ring, ring.height() / 2.0, ring.height() / 2.0)
    painter.restore()


def _with_alpha(color: QColor, ratio: float) -> QColor:
    """同色不同透明度：用于箭头描边与白底互相淡入淡出。"""
    faded = QColor(color)
    faded.setAlpha(round(color.alpha() * max(0.0, min(1.0, ratio))))
    return faded


@lru_cache(maxsize=8)
def _mode_button_font(point_size: float = MODE_BUTTON_POINT_SIZE) -> QFont:
    """模式按钮的文字字体：半粗，字号随窗口缩放（基准 13pt）。

    样式表给全局文字定的是 9.5pt，而这两个按钮是整页唯一的操作入口；字体在这里显式
    给出（并用于绘制与量宽），不再依赖样式表，于是按钮无论被谁 polish 都保持同一尺寸。
    """
    font = QFont()
    font.setFamilies(list(FONT_FAMILIES))
    font.setPointSizeF(point_size)
    font.setWeight(QFont.DemiBold)
    return font


@lru_cache(maxsize=1)
def _arrow_glyph() -> QPainterPath:
    """箭头的描边字形：一个上指的 V 加一条竖线，坐标取自原 SVG 的 16x19 视图框。

    原图是 2px 描边的 ``^`` 加竖杆（不是实心三角），因此这里只给路径，描边由画笔给出。
    """
    path = QPainterPath()
    path.moveTo(2.6, 7.6)
    path.lineTo(8.0, 2.2)
    path.lineTo(13.4, 7.6)
    path.moveTo(8.0, 2.2)
    path.lineTo(8.0, 16.8)
    return path


__all__ = [
    "ARROW_GLYPH_HEIGHT",
    "ARROW_SIZE",
    "CONTENT_GAP",
    "FILL_DURATION",
    "FOREGROUND_DURATION",
    "LOAD_LINK_POINT_SIZE",
    "MODE_BUTTON_POINT_SIZE",
    "PILL_HEIGHT",
    "PILL_PADDING_X",
    "REFERENCE_SIZE",
    "SCALE_MAX",
    "SCALE_MIN",
    "SHADOW_ALPHA",
    "SHADOW_LAYERS",
    "SHADOW_MARGIN",
    "SHADOW_OFFSET",
    "SHADOW_SPREAD",
    "SUBTITLE_POINT_SIZE",
    "TITLE_POINT_SIZE",
    "mode_button_size",
    "mode_button_text_width",
    "paint_mode_button",
]
