"""仪器排布页的场景：设计画布常量、格位绘制、矩形插值与电源卡变形。

流程位置：Widgets 的 :class:`presentation.qt.rack_overview_page.RackOverviewPage`
与 QML 的 ``RackOverviewCardPainted`` 共用一个画面。本模块给出格位/空位/托盘的
画法、发现页卡片到格位卡片的矩形插值，以及电源卡“上边不动、下边收拢”的完整
变形链（位图淡出、设备码的位置与字号插值）。

只依赖 QtCore/QtGui 与 ``theme``：不导入 QWidget，也不导入任何一个宿主。绘制
函数的输入全部显式给出（条目、起止矩形、进度、画布缩放），模块不持有控件状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

from .instrument_card_model import CARD_HEIGHT, CARD_WIDTH
from .theme import CARD_RADIUS, TOKENS, card_code_font

# ---- 设计坐标：整张示意图按固定画布排版，再等比缩放到页面可用区域 ---------------
# 画布尺寸与效果图一致（约 1.7:1）。所有绘制都用设计坐标，缩放与居中只在画布外做，
# 因此文字、圆角与线宽的比例不会随窗口变化而走样。
_DESIGN_WIDTH = 1120.0
_DESIGN_HEIGHT = 664.0

#: 顶部电源托盘：三张窄卡；三台电源时与九宫格的三列同宽同列，向下拖正好落到同一列。
_TILE_WIDTH = 170.0
_TILE_HEIGHT = 80.0
_TILE_GAP = 22.0
#: 整块（托盘、九宫格、箭头）比原来的版面低一点，更靠近下面的测试链路。
_TRAY_TOP = 44.0

#: 九宫格：现场电源架的 3×3 摆位，每格最多一台电源。
#: 空格虚线与缩小后的电源卡片同高，电源拖进格子时不会先换一个尺寸。
_SLOT_COLUMNS = 3
_SLOT_ROWS = 3
_SLOT_COUNT = _SLOT_COLUMNS * _SLOT_ROWS
_SLOT_HEIGHT = _TILE_HEIGHT
_SLOT_H_GAP = _TILE_GAP
_SLOT_V_GAP = 12.0
_GRID_TOP = _TRAY_TOP + _TILE_HEIGHT + 26.0
_GRID_WIDTH = _SLOT_COLUMNS * _TILE_WIDTH + (_SLOT_COLUMNS - 1) * _SLOT_H_GAP
_GRID_LEFT = (_DESIGN_WIDTH - _GRID_WIDTH) / 2.0

#: 向下箭头：从九宫格指向 DUT，表示架子给功放供电。
_ARROW_WIDTH = 34.0
_ARROW_HEIGHT = 40.0
_ARROW_TOP = _GRID_TOP + _SLOT_ROWS * _SLOT_HEIGHT + (
    _SLOT_ROWS - 1
) * _SLOT_V_GAP + 16.0

#: 左右两张仪器卡片：保持设备发现页的卡片尺寸（190×252）。
_CARD_MARGIN = 24.0
_CARD_TOP = _DESIGN_HEIGHT - 8.0 - CARD_HEIGHT
_CHAIN_Y = _CARD_TOP + CARD_HEIGHT / 2.0

#: 两个功放三角：Driver 在左、DUT 在右，横向不再拉长（宽高接近）。
#: 三段射频线等长：信号源—Driver、Driver—DUT、DUT—频谱仪；四件仪器因此大致等距，
#: 中间那段也有足够的长度把射频线完整画出来。
_AMP_WIDTH = 88.0
_AMP_HEIGHT = 86.0

_CENTER_X = _DESIGN_WIDTH / 2.0
_CHAIN_LEFT = _CARD_MARGIN + CARD_WIDTH
_CHAIN_RIGHT = _DESIGN_WIDTH - _CARD_MARGIN - CARD_WIDTH
_CHAIN_SPAN = _CHAIN_RIGHT - _CHAIN_LEFT
_AMP_GAP = (_CHAIN_SPAN - _AMP_WIDTH * 2.0) / 3.0
_DRIVER_RECT = QRectF(
    _CHAIN_LEFT + _AMP_GAP,
    _CHAIN_Y - _AMP_HEIGHT / 2.0,
    _AMP_WIDTH,
    _AMP_HEIGHT,
)
_DUT_RECT = QRectF(
    _DRIVER_RECT.right() + _AMP_GAP,
    _CHAIN_Y - _AMP_HEIGHT / 2.0,
    _AMP_WIDTH,
    _AMP_HEIGHT,
)

#: 无驱放测试的链路：没有 Driver，唯一的主功放停在链路正中，两侧射频线等长。
_SOLO_DUT_RECT = QRectF(
    _CENTER_X - _AMP_WIDTH / 2.0,
    _CHAIN_Y - _AMP_HEIGHT / 2.0,
    _AMP_WIDTH,
    _AMP_HEIGHT,
)

#: 卡片整体上滑的起点：至少让九宫格顶边落到画布下方。
_GROUP_SLIDE = _DESIGN_HEIGHT - _GRID_TOP + 24.0

#: 动画时长：与效果图一致的轻快节奏；点击可立即结束。
_TRANSITION_MS = 700

#: 点“下一步”后把除电源卡片以外的内容淡出，再切到电源配置页。
_FINISH_MS = 260

#: 顶部标题行在卡片动画**完全停下之后**才淡入的时长；返回时按下“上一步”立即隐藏。
#: 不按动画进度提前淡入，卡片还在动的时候标题行绝不会出现。
_HEADER_FADE_IN_MS = 160

# ---- 配色与字体：全部来自统一主题令牌 -----------------------------------------
_CANVAS = QColor(TOKENS["canvas"])
_SURFACE = QColor(TOKENS["surface"])
_INK = QColor(TOKENS["text"])
_BORDER = QColor(TOKENS["border"])
_PRIMARY = QColor(TOKENS["primary"])
_PRIMARY_SOFT = QColor(TOKENS["primary_soft"])

#: 电源卡缩小的最后一段把卡片位图淡出。卡片下边收拢到托盘卡片高度时，位图里剩下的
#: 一截仪器图会被裁在卡片底边；淡掉之后动画终点与静止卡片完全一致，不会在结束时跳一下。
_MORPH_IMAGE_FADE_START = 0.8

#: 卡片里设备码的左右留白：静止卡片与缩小动画终点共用，两边文字位置因此完全一致。
_TILE_TEXT_INSET = 10.0

#: 拖拽跟手位图相对静止卡片的缩放：拿起电源时略微收小，放下时再回到格位大小。
_DRAG_PREVIEW_SCALE = 0.9

#: 九宫格空位的虚线：与效果图一致的深色细虚线。
_SLOT_PEN = QPen(_INK, 2.0, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
_SLOT_PEN.setDashPattern([5.0, 4.0])


#: 功放三角里的器件名：与效果图一致的衬线字体，居中写在三角形重心上。
_AMP_FONT_FAMILIES = ("Times New Roman", "Liberation Serif", "DejaVu Serif")
_AMP_FONT_SIZE = 13.0


def _amplifier_font() -> QFont:
    font = QFont()
    font.setFamilies(list(_AMP_FONT_FAMILIES))
    font.setStyleHint(QFont.StyleHint.Serif)
    font.setPointSizeF(_AMP_FONT_SIZE)
    font.setBold(True)
    return font


def _amplifier_text_rect(rect: QRectF) -> QRectF:
    """器件名在三角里的绘制区域：以三角形重心（横向 1/3 处）为文字中心。

    指向右侧的等腰三角，肉眼看最居中的位置是重心而不是外接矩形的中心：文字区域
    取左起 2/3 宽，中心正好落在重心的横坐标上，长一点的 ``Driver`` 也不会顶到右尖角。
    """
    return QRectF(rect.left(), rect.top(), rect.width() * 2.0 / 3.0, rect.height())


def _elided(font: QFont, text: str, width: float) -> str:
    """按可用宽度裁掉过长的设备码；单行显示，不改变格子高度。"""
    if not text:
        return ""
    metrics = QFontMetricsF(font)
    return metrics.elidedText(text, Qt.ElideRight, max(1.0, float(width)))


def _rounded(rect: QRectF, radius: float = CARD_RADIUS) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def paint_rack_tile(painter: QPainter, rect: QRectF, text: str, font: QFont,
                    *, highlighted: bool = False) -> None:
    painter.save()
    painter.fillPath(_rounded(rect), _PRIMARY_SOFT if highlighted else _SURFACE)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(_PRIMARY if highlighted else _BORDER, 1.0))
    painter.drawPath(_rounded(rect, 0.5))
    painter.setPen(_INK)
    painter.setFont(font)
    inner = rect.adjusted(_TILE_TEXT_INSET, 0.0, -_TILE_TEXT_INSET, 0.0)
    painter.drawText(inner, int(Qt.AlignCenter), _elided(font, text, inner.width()))
    painter.restore()


def paint_rack_slot(painter: QPainter, rect: QRectF, *, highlighted: bool) -> None:
    if highlighted:
        painter.setBrush(_PRIMARY_SOFT)
        painter.setPen(QPen(_PRIMARY, 2.0))
    else:
        painter.setBrush(Qt.NoBrush)
        painter.setPen(_SLOT_PEN)
    painter.drawRoundedRect(rect, CARD_RADIUS, CARD_RADIUS)


def paint_rack_tray_target(painter: QPainter, rect: QRectF) -> None:
    pen = QPen(_PRIMARY, 2.0, Qt.DashLine)
    pen.setDashPattern([5.0, 4.0])
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(rect, CARD_RADIUS, CARD_RADIUS)


def _lerp(start: float, end: float, t: float) -> float:
    return start + (end - start) * t


def _morph_image_fade(progress: float) -> float:
    """电源卡位图在缩小末段的剩余不透明度：1 完整、0 已淡出。

    最后一段只留底色与设备码，卡片位图淡掉，动画终点因此与静止卡片逐像素一致。
    """
    if progress <= _MORPH_IMAGE_FADE_START:
        return 1.0
    span = 1.0 - _MORPH_IMAGE_FADE_START
    return max(0.0, min(1.0, (1.0 - float(progress)) / span))


def _morph_code_font(
    tile_font: QFont,
    card_font: QFont,
    scale: float,
    progress: float,
    *,
    reverse: bool = False,
) -> QFont:
    """缩小过程中设备码的字号。

    起点按画布缩放折算：结果区卡片那一端在屏幕上与真实卡片同大；格位卡片那一端直接
    用格位卡片的字号，与静止卡片的文字完全一致。``reverse`` 为真时是返回动画
    （格位卡片 → 结果区卡片），两端交换，因此在结果区页面上看到的字号与动画最后一帧
    仍然一致。
    """
    font = QFont(tile_font)
    ratio = scale if scale > 0.0 else 1.0
    card_size = card_font.pointSizeF() / ratio
    tile_size = tile_font.pointSizeF()
    font.setPointSizeF(
        _lerp(tile_size, card_size, progress)
        if reverse
        else _lerp(card_size, tile_size, progress)
    )
    return font


def _morph_code_rect(
    rect: QRectF,
    row: QRectF,
    factor: float,
    progress: float,
    *,
    reverse: bool = False,
) -> QRectF:
    """设备码在缩小过程中的绘制矩形：卡片上的那一行与格位卡片内的居中区域之间过渡。"""
    card_rect = QRectF(
        rect.x() + row.x() * factor,
        rect.y() + row.y() * factor,
        row.width() * factor,
        row.height() * factor,
    )
    tile_rect = rect.adjusted(_TILE_TEXT_INSET, 0.0, -_TILE_TEXT_INSET, 0.0)
    if reverse:
        return _lerp_rect(tile_rect, card_rect, progress)
    return _lerp_rect(card_rect, tile_rect, progress)


def _lerp_rect(start: QRectF, end: QRectF, t: float) -> QRectF:
    return QRectF(
        _lerp(start.x(), end.x(), t),
        _lerp(start.y(), end.y(), t),
        _lerp(start.width(), end.width(), t),
        _lerp(start.height(), end.height(), t),
    )


def _draw_pixmap(painter: QPainter, pixmap: QPixmap, target: QRectF) -> None:
    """把整张位图按逻辑尺寸缩放进 ``target``；保留位图自己的屏幕像素比。"""
    ratio = float(pixmap.devicePixelRatio()) or 1.0
    width = pixmap.width() / ratio
    height = pixmap.height() / ratio
    if width <= 0.0 or height <= 0.0 or target.isEmpty():
        return
    painter.save()
    painter.translate(target.topLeft())
    painter.scale(target.width() / width, target.height() / height)
    painter.drawPixmap(QPointF(0.0, 0.0), pixmap)
    painter.restore()


@dataclass(frozen=True)
class RackCardEntry:
    """一张要进入本页的仪器卡片：角色、缩写设备码、正面位图与动画起点。

    ``start_rect_global`` 是点击“下一步”时该卡片在屏幕上的矩形（全局坐标）。页面在
    第一次绘制时把它换算到画布坐标，因此动画起点与结果区里看到的位置一致，不需要
    截取控件、也不依赖上一页的布局对象。

    ``code_row`` 是设备码在卡片位图里的矩形（卡片坐标）。电源卡缩小时，页面按它在
    卡片上的位置单独画出设备码，并把它平滑地送到卡片中心；位图本身不画设备码（见
    :func:`presentation.qt.card_assets.render_card_front` 的 ``include_code``），
    因此这行字不会随卡片一起缩小、也不会在动画结束时突然变大。
    """

    role_key: str
    code: str
    front: QPixmap
    start_rect_global: QRect
    code_row: QRectF | None = None
    model: str = ""
    role: str = ""
    address: str = ""


def _cable_source() -> tuple[QPixmap, QRectF] | None:
    """读取电缆照片并按内容包围盒裁掉透明留白；读不到时返回 ``None``（改画直线）。"""
    path = Path(__file__).resolve().parents[2] / "assets" / "cable.png"
    pixmap = QPixmap(str(path))
    if pixmap.isNull():
        return None
    image = pixmap.toImage().convertToFormat(QImage.Format_RGBA8888)
    width, height = image.width(), image.height()
    stride = image.bytesPerLine()
    buffer = bytes(image.constBits())
    columns: list[int] = []
    rows: list[int] = []
    for y in range(height):
        row = buffer[y * stride: (y + 1) * stride]
        for x in range(width):
            if row[x * 4 + 3] > 10:
                columns.append(x)
                rows.append(y)
    if not columns or not rows:
        return pixmap, QRectF(0, 0, pixmap.width(), pixmap.height())
    left, right = min(columns), max(columns) + 1
    top, bottom = min(rows), max(rows) + 1
    return pixmap, QRectF(left, top, right - left, bottom - top)


_CABLE_ASSET: tuple[QPixmap, QRectF] | None = None


def _cable_asset() -> tuple[QPixmap, QRectF] | None:
    global _CABLE_ASSET
    if _CABLE_ASSET is None:
        _CABLE_ASSET = _cable_source()
    return _CABLE_ASSET


def paint_power_morph(
    painter: QPainter, entry: RackCardEntry, start: QRectF, end: QRectF,
    progress: float, scale: float, tile_font: QFont, *, reverse: bool = False,
) -> None:
    rect = _lerp_rect(start, end, progress)
    if rect.width() <= 0.0 or rect.height() <= 0.0:
        return
    ratio = float(entry.front.devicePixelRatio()) or 1.0
    natural_width = entry.front.width() / ratio
    natural_height = entry.front.height() / ratio
    factor = rect.width() / natural_width if natural_width > 0.0 else 0.0
    # 返回动画里 progress 是“已经回到卡片”的比例，位图淡出的方向要跟着反过来。
    fade = _morph_image_fade(1.0 - progress if reverse else progress)

    painter.save()
    painter.setClipPath(_rounded(rect))
    painter.fillPath(_rounded(rect), _SURFACE)
    if natural_width > 0.0 and natural_height > 0.0 and fade > 0.0:
        painter.setOpacity(painter.opacity() * fade)
        draw = QRectF(rect.x(), rect.y(), rect.width(), natural_height * factor)
        _draw_pixmap(painter, entry.front, draw)
    painter.restore()

    # 位图自己带 1px 边；淡出时由这一道同样的 1px 边接上，轮廓粗细始终不变。
    painter.save()
    painter.setBrush(Qt.NoBrush)
    painter.setOpacity(painter.opacity() * (1.0 - fade))
    painter.setPen(QPen(_BORDER, 1.0))
    painter.drawPath(_rounded(rect, 0.5))
    painter.restore()

    _paint_morph_code(
        painter,
        entry,
        rect,
        factor,
        progress,
        scale=scale,
        tile_font=tile_font,
        reverse=reverse,
    )

def _paint_morph_code(
    painter: QPainter,
    entry: RackCardEntry,
    rect: QRectF,
    factor: float,
    progress: float,
    *,
    scale: float,
    tile_font: QFont,
    reverse: bool,
) -> None:
    """设备码：在卡片上的位置与收拢卡片中心之间平滑过渡，字号同步过渡。"""
    row = entry.code_row
    if row is None or not entry.code or factor <= 0.0:
        return
    font = _morph_code_font(
        tile_font,
        card_code_font(),
        scale,
        progress,
        reverse=reverse,
    )
    text_rect = _morph_code_rect(rect, row, factor, progress, reverse=reverse)
    painter.save()
    painter.setFont(font)
    painter.setPen(_INK)
    painter.drawText(
        text_rect,
        int(Qt.AlignCenter),
        _elided(font, entry.code, max(1.0, text_rect.width())),
    )
    painter.restore()


#: 跨模块消费面：Quick 绘制项与测试取公开名，不再导入宿主的私有符号。
lerp_rect = _lerp_rect
draw_pixmap = _draw_pixmap

__all__ = [
    "RackCardEntry",
    "paint_rack_tile",
    "paint_rack_slot",
    "paint_rack_tray_target",
    "paint_power_morph",
    "lerp_rect",
    "draw_pixmap",
]
