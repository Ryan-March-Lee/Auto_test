"""电源通道卡面的共享绘制：布局几何、绘制函数与静态导出。

B2 把卡面布局与绘制从控件模块 ``power_card`` 迁到这里，Widgets
（:meth:`PowerSupplyCard.paintEvent`）与 Quick（形变覆盖层用
:func:`render_power_card` 生成卡面位图）因此读同一份实现，卡面像素不再随前端变化。

界面语义、控件与输入适配仍留在 ``power_card.py``。本模块只吃
:class:`presentation.qt.power_card_model.PowerSupplyCardData` 与显式传入的交互进度
（滚筒位置、``Cal.`` 进度、悬停 / 焦点 / 按下），不读控件状态，也不导入
``PySide6.QtWidgets``：

- :func:`power_card_layout` 给出整张卡 440×186 的几何（通道色块、角色滚筒、
  ``Cal.`` 标记、工作值 / 保护 / 顺序三行），控件命中区按同一份矩形缩放；
- :func:`_paint_power_card` 把整张卡画到 ``QPainter`` 上，控件与导出位图共用；
- :func:`render_power_card` 在透明位图上按固定 DPR 渲染完整正面，供预览、导出与
  Quick 形变覆盖层使用。

绘制必须在创建 ``QApplication`` 之后、在 GUI 线程里调用；``render_power_card``
保持 ``QPixmap`` 与固定 DPR 的输出语义。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QFont,
    QFontMetricsF,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)

from .power_card_model import (
    CHANNEL_MODE_LABELS,
    CHANNEL_MODES,
    CHANNEL_NAMES,
    POWER_CARD_HEIGHT,
    POWER_CARD_RADIUS,
    POWER_CARD_WIDTH,
    PROTECTION_KINDS,
    PowerSupplyCardData,
)
from .theme import TOKENS, card_code_font, card_status_font

__all__ = [
    "PowerCardLayout",
    "PowerChannelLayout",
    "power_card_layout",
    "render_power_card",
]

#: 通道色块到卡片外沿的内缩；两块色块之间因此留下 :data:`_PANEL_GAP` 宽的白缝。
_PANEL_INSET = 5.0
#: 两块通道色块中央的白缝宽度；通道区分靠这条缝，卡面不再画 1px 分隔线。
_PANEL_GAP = 10.0
#: 通道色块的圆角；比卡片圆角小 2，内缩后与卡片轮廓平行。
_PANEL_RADIUS = 10.0

# ---- 卡面几何：所有位置都由这一组常量算出，绘制与控件命中区共用 -----------------
_PADDING = 14.0
_HALF_WIDTH = POWER_CARD_WIDTH / 2.0
# 供电角色滚筒：贴住左右外侧上角。再压扁一档到 40 高，并把顶边下移到 12：
# 色块顶边的强调线在 y=5–7，滚筒自身还有向上约 4.5 的外阴影，顶边留在 6 会把
# 那条色条盖掉；下移后色条完整露出，滚筒底边 52 仍在 VS/IS 行（y=72）上方。
# 三档每行约 13.3 逻辑像素，当前档字约 12px。
_SELECTOR_WIDTH = 84.0
_SELECTOR_HEIGHT = 40.0
_SELECTOR_TOP = 12.0
_SELECTOR_INSET_X = 12.0
_SELECTOR_RADIUS = 11.0
_SELECTOR_ROW_HEIGHT = _SELECTOR_HEIGHT / 3.0
#: ``Cal.`` 效率计算标记：贴在角色滚筒靠卡面中央的一侧，与滚筒同一条中线。
#: 左右两侧各留 8 的间距，正好落在滚筒与顶部设备码铭牌之间。
_CALIBRATION_WIDTH = 36.0
_CALIBRATION_HEIGHT = 22.0
_CALIBRATION_GAP = 8.0
_CALIBRATION_RADIUS = 11.0
_CALIBRATION_TOP = _SELECTOR_TOP + (_SELECTOR_HEIGHT - _CALIBRATION_HEIGHT) / 2.0
# 设备码铭牌：顶部正中的白色圆角牌，宽度足够放下 8 位等宽设备码而不被省略。
_TITLE_WIDTH = 148.0
_TITLE_HEIGHT = 46.0
_TITLE_TOP = 8.0
#: ``VS`` / ``IS`` 一行的顶边：铭牌与角色滚筒让出的空行删除后，工作值直接上移。
_GRID_TOP = 72.0
_ROW_HEIGHT = 34.0
#: 工作值行与保护行之间不留空行：保护勾选紧贴 VS/IS，视觉上属于同一组设置。
_VALUE_PROTECTION_GAP = 0.0
#: 保护行与最下面的顺序/间隔行之间留足距离，把两组设置分开。
_PROTECTION_SETTING_GAP = 16.0
_BOX_HEIGHT = 30.0
_LABEL_WIDTH = 24.0
_LABEL_GAP = 4.0
#: 同一行两个格子之间的横向间距；与纵向的行间距分开取值。
_CELL_GAP = 10.0
_CELL_WIDTH = (_HALF_WIDTH - 2.0 * _PADDING - _CELL_GAP) / 2.0
_BOX_WIDTH = _CELL_WIDTH - _LABEL_WIDTH - _LABEL_GAP
#: 第一行只剩工作值：VS（电压设定）、IS（电流设定）。
_VALUE_TEXTS = ("VS", "IS")
#: 四个勾选框的卡面文字统一写「10%保护」：电压/电流的区分交给左右位置（分别压在
#: VS / IS 数值框下方）与悬浮提示，卡面不再出现“电压/电流”字样，也不再有底部说明行。
_PROTECTION_TEXTS = ("10%保护", "10%保护")
#: 保护勾选框一行比工作值一行矮一点，紧贴 VS/IS 行时仍留出文字高度。
_PROTECTION_ROW_HEIGHT = 26.0
#: 最下面一行：左边上电顺序、右边上电间隔；行高保持 30。
_SETTING_ROW_HEIGHT = 30.0
#: 顺序/间隔控件本身比行矮 2，和数值框的纵向留白一致。
_SETTING_BOX_HEIGHT = 28.0
_SETTING_TOP = (
    _GRID_TOP
    + _ROW_HEIGHT
    + _VALUE_PROTECTION_GAP
    + _PROTECTION_ROW_HEIGHT
    + _PROTECTION_SETTING_GAP
)
#: 勾选框方块固定 14 逻辑像素，并与上一行的 ``VS`` / ``IS`` 标签共用同一条中线；
#: 文字从数值框的左边缘开始，因此「10%保护」与「12.00」左对齐。
_INDICATOR_SIZE = 14.0
_INDICATOR_INSET = (_LABEL_WIDTH - _INDICATOR_SIZE) / 2.0

# ---- 配色：全部来自 TOKENS，关闭态只换 token，不另造一套灰 ----------------------
_SURFACE = QColor(TOKENS["surface"])
_SURFACE_ALT = QColor(TOKENS["surface_alt"])
_COOL = QColor(TOKENS["channel_cool"])
_WARM = QColor(TOKENS["channel_warm"])
_OFF = QColor(TOKENS["disabled_bg"])
_BORDER = QColor(TOKENS["border"])
_BORDER_STRONG = QColor(TOKENS["border_strong"])
_TEXT = QColor(TOKENS["text"])
_TEXT_MUTED = QColor(TOKENS["text_muted"])
_DISABLED_TEXT = QColor(TOKENS["disabled_text"])
_PRIMARY = QColor(TOKENS["primary"])
_WARNING = QColor(TOKENS["warning"])
# 角色滚筒：深色玻璃槽体、金属拉丝底、红色指示点；当前档白字，邻档灰字。
_SELECTOR_BODY = QColor(TOKENS["mode_selector_body"])
_SELECTOR_BODY_BOTTOM = QColor(TOKENS["mode_selector_body_bottom"])
_SELECTOR_METAL = QColor(TOKENS["mode_selector_metal"])
_SELECTOR_METAL_DARK = QColor(TOKENS["mode_selector_metal_dark"])
_SELECTOR_BORDER = QColor(TOKENS["mode_selector_border"])
_SELECTOR_BORDER_HOVER = QColor(TOKENS["mode_selector_border_hover"])
_SELECTOR_ACCENT = QColor(TOKENS["mode_selector_accent"])
_SELECTOR_TEXT = QColor(TOKENS["mode_selector_text"])
_SELECTOR_TEXT_IDLE = QColor(TOKENS["mode_selector_text_idle"])
_SELECTOR_FOCUS = QColor(TOKENS["mode_selector_focus"])


# ---- 几何 ------------------------------------------------------------------


@dataclass(frozen=True)
class PowerChannelLayout:
    """一个通道在卡面坐标系里的位置：面板、角色滚筒、两个值与两个勾选框。"""

    channel: str
    #: 通道整块命中区（半个卡片），滚筒控件与编辑控件都落在里面。
    panel: QRectF
    #: 实际绘制的圆角色块：从 :attr:`panel` 内缩 5，两块之间留 10 白缝。
    panel_surface: QRectF
    #: 供电角色滚筒（OFF / DUT / Driver）的卡面矩形，也是透明命中区。
    mode_selector: QRectF
    #: ``Cal.`` 效率计算标记的整块命中区：贴在滚筒靠卡面中央的一侧。
    calibration_toggle: QRectF
    value_labels: tuple[QRectF, ...]
    value_boxes: tuple[QRectF, ...]
    #: 两个保护勾选框的整块命中区（方块 + 文字），顺序是电压、电流。
    protection_checks: tuple[QRectF, ...]
    #: 两个保护勾选框的方块本身，绘制与焦点框用它。
    protection_indicators: tuple[QRectF, ...]
    #: 两个保护勾选框的文字区，左边缘与上一行数值框对齐。
    protection_labels: tuple[QRectF, ...]
    #: 最下面一行的两个标签：左边「顺序」、右边「间隔」。
    power_labels: tuple[QRectF, ...]
    #: 最下面一行的两个控件：上电顺序下拉框、上电间隔数值框。
    power_controls: tuple[QRectF, ...]


@dataclass(frozen=True)
class PowerCardLayout:
    """整张卡片的几何：卡片、设备码铭牌与左右两个通道。"""

    card: QRectF
    #: 顶部正中设备码铭牌的矩形（不再是一条通栏标题带）。
    title: QRectF
    channels: tuple[PowerChannelLayout, ...]


def power_card_layout() -> PowerCardLayout:
    """算出整张卡片的几何；绘制、命中区与测试都读这一份结果。

    卡片尺寸固定，因此不需要宽高参数。左右通道按 :data:`CHANNEL_NAMES` 的顺序
    排列，每个通道的角色滚筒贴住自己外侧的上角，工作值与保护勾选框依次往下排，
    最下面是上电顺序/间隔；保护行紧贴工作值行。:attr:`PowerChannelLayout.panel` 是
    半个卡片的命中区；真正画出来的圆角色块是内缩 5、中央留 10 白缝的
    :attr:`PowerChannelLayout.panel_surface`。
    """
    card = QRectF(0.0, 0.0, float(POWER_CARD_WIDTH), float(POWER_CARD_HEIGHT))
    title = QRectF(
        (POWER_CARD_WIDTH - _TITLE_WIDTH) / 2.0,
        _TITLE_TOP,
        _TITLE_WIDTH,
        _TITLE_HEIGHT,
    )
    channels: list[PowerChannelLayout] = []
    for index, name in enumerate(CHANNEL_NAMES):
        left = index * _HALF_WIDTH
        panel = QRectF(
            left,
            0.0,
            _HALF_WIDTH,
            float(POWER_CARD_HEIGHT),
        )
        panel_surface = QRectF(
            left + _PANEL_INSET,
            _PANEL_INSET,
            _HALF_WIDTH - _PANEL_INSET - _PANEL_GAP / 2.0,
            float(POWER_CARD_HEIGHT) - 2.0 * _PANEL_INSET,
        )
        # 滚筒贴住本通道的外侧上角：左通道靠左，右通道靠右，两个滚筒的水平线一致。
        if index == 0:
            selector_x = left + _SELECTOR_INSET_X
        else:
            selector_x = left + _HALF_WIDTH - _SELECTOR_INSET_X - _SELECTOR_WIDTH
        mode_selector = QRectF(
            selector_x,
            _SELECTOR_TOP,
            _SELECTOR_WIDTH,
            _SELECTOR_HEIGHT,
        )
        # ``Cal.`` 标记贴在滚筒朝卡面中央的一侧，与滚筒同一条水平中线；
        # 位置由滚筒外沿算出，左右两个通道因此镜像对称。
        if index == 0:
            calibration_x = mode_selector.right() + _CALIBRATION_GAP
        else:
            calibration_x = mode_selector.left() - _CALIBRATION_GAP - _CALIBRATION_WIDTH
        calibration_toggle = QRectF(
            calibration_x,
            _CALIBRATION_TOP,
            _CALIBRATION_WIDTH,
            _CALIBRATION_HEIGHT,
        )
        value_labels: list[QRectF] = []
        value_boxes: list[QRectF] = []
        for value_index in range(len(_VALUE_TEXTS)):
            cell_x = left + _PADDING + value_index * (_CELL_WIDTH + _CELL_GAP)
            cell_y = _GRID_TOP
            value_labels.append(
                QRectF(cell_x, cell_y, _LABEL_WIDTH, _ROW_HEIGHT)
            )
            value_boxes.append(
                QRectF(
                    cell_x + _LABEL_WIDTH + _LABEL_GAP,
                    cell_y + (_ROW_HEIGHT - _BOX_HEIGHT) / 2.0,
                    _BOX_WIDTH,
                    _BOX_HEIGHT,
                )
            )
        protection_checks: list[QRectF] = []
        protection_indicators: list[QRectF] = []
        protection_labels: list[QRectF] = []
        for protection_index in range(len(PROTECTION_KINDS)):
            cell_x = left + _PADDING + protection_index * (_CELL_WIDTH + _CELL_GAP)
            cell_y = _GRID_TOP + _ROW_HEIGHT + _VALUE_PROTECTION_GAP
            protection_checks.append(
                QRectF(cell_x, cell_y, _CELL_WIDTH, _PROTECTION_ROW_HEIGHT)
            )
            # 方块与上一行 ``VS`` / ``IS`` 标签同一条中线；文字与数值框左对齐。
            protection_indicators.append(
                QRectF(
                    cell_x + _INDICATOR_INSET,
                    cell_y + (_PROTECTION_ROW_HEIGHT - _INDICATOR_SIZE) / 2.0,
                    _INDICATOR_SIZE,
                    _INDICATOR_SIZE,
                )
            )
            protection_labels.append(
                QRectF(
                    cell_x + _LABEL_WIDTH + _LABEL_GAP,
                    cell_y,
                    _BOX_WIDTH,
                    _PROTECTION_ROW_HEIGHT,
                )
            )
        power_labels: list[QRectF] = []
        power_controls: list[QRectF] = []
        for setting_index in range(2):
            cell_x = left + _PADDING + setting_index * (_CELL_WIDTH + _CELL_GAP)
            power_labels.append(
                QRectF(cell_x, _SETTING_TOP, _LABEL_WIDTH, _SETTING_ROW_HEIGHT)
            )
            power_controls.append(
                QRectF(
                    cell_x + _LABEL_WIDTH + _LABEL_GAP,
                    _SETTING_TOP + (_SETTING_ROW_HEIGHT - _SETTING_BOX_HEIGHT) / 2.0,
                    _BOX_WIDTH,
                    _SETTING_BOX_HEIGHT,
                )
            )
        channels.append(
            PowerChannelLayout(
                channel=name,
                panel=panel,
                panel_surface=panel_surface,
                mode_selector=mode_selector,
                calibration_toggle=calibration_toggle,
                value_labels=tuple(value_labels),
                value_boxes=tuple(value_boxes),
                protection_checks=tuple(protection_checks),
                protection_indicators=tuple(protection_indicators),
                protection_labels=tuple(protection_labels),
                power_labels=tuple(power_labels),
                power_controls=tuple(power_controls),
            )
        )
    return PowerCardLayout(card=card, title=title, channels=tuple(channels))


# ---- 绘制 ------------------------------------------------------------------


def _rounded(rect: QRectF, inset: float = 0.0) -> QPainterPath:
    """卡片轮廓：圆角取电源卡自己的半径；``inset`` 用于把描边画在轮廓以内。"""
    adjusted = rect.adjusted(inset, inset, -inset, -inset)
    radius = max(1.0, POWER_CARD_RADIUS - inset)
    path = QPainterPath()
    path.addRoundedRect(adjusted, radius, radius)
    return path


def _value_label_font() -> QFont:
    """两个值的缩写 ``VS`` / ``IS``：10pt 等宽加粗。"""
    font = QFont(card_code_font())
    font.setPointSizeF(10.0)
    return font


def _value_font() -> QFont:
    """数值本身：12pt 等宽加粗，保证 ``50.00`` 这类五位数也放得下。"""
    font = QFont(card_code_font())
    font.setPointSizeF(12.0)
    return font


def _protection_font() -> QFont:
    """勾选框文字“电压保护”“电流保护”：9pt 中等字重，用界面字体保证中文清晰。"""
    font = QFont(card_status_font())
    font.setPointSizeF(9.0)
    font.setWeight(QFont.Weight.DemiBold)
    return font


def _calibration_font() -> QFont:
    """``Cal.`` 标记：8.5pt 等宽加粗，放在 36×22 的小圆角矩形里仍清晰。"""
    font = QFont(card_code_font())
    font.setPointSizeF(8.5)
    font.setWeight(QFont.Weight.Bold)
    return font


def _accent(index: int) -> QColor:
    """通道强调色：左边琥珀（``warning``），右边蓝（``primary``）。"""
    return _WARNING if index == 0 else _PRIMARY


def _panel_fill(index: int, enabled: bool) -> QColor:
    """通道底色：开启时左浅琥珀/右浅蓝，关闭时统一降到禁用灰。"""
    if not enabled:
        return _OFF
    return _WARM if index == 0 else _COOL


def _rounded_rect(rect: QRectF, radius: float) -> QPainterPath:
    """任意圆角矩形轮廓；铭牌与投影用同一个半径族。"""
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def _paint_title(painter: QPainter, data: PowerSupplyCardData, rect: QRectF) -> None:
    """设备码铭牌：顶部正中的白色圆角牌，压住左右两半的分界线。

    牌面比通道底色亮，设备码因此不会被两半的黄/蓝底色染色；外沿叠两层极淡的
    ``text`` 色圆角矩形当投影，不依赖模糊滤镜，离屏渲染与页面显示一致。
    """
    radius = 12.0
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(Qt.NoPen)
    for grow, alpha in ((3.0, 0.045), (1.6, 0.070)):
        shadow = rect.adjusted(-grow, -grow + 2.0, grow, grow + 2.0)
        painter.fillPath(
            _rounded_rect(shadow, radius + grow),
            _with_alpha(_TEXT, alpha),
        )
    plate = _rounded_rect(rect, radius)
    painter.fillPath(plate, _SURFACE)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(_BORDER, 1.0))
    painter.drawPath(plate)

    font = card_code_font()
    painter.setFont(font)
    painter.setPen(_TEXT if data.code else _TEXT_MUTED)
    metrics = QFontMetricsF(font)
    available = max(0.0, rect.width() - 20.0)
    elided = metrics.elidedText(data.code or "—", Qt.ElideRight, available)
    painter.drawText(
        rect.adjusted(10.0, 0.0, -10.0, 0.0),
        int(Qt.AlignCenter),
        elided,
    )
    painter.restore()


def _paint_channel_panel(
    painter: QPainter,
    layout: PowerChannelLayout,
    index: int,
    enabled: bool,
) -> None:
    """通道圆角色块：内缩、浅纵向渐变、顶部强调线与贴缝内阴影。

    两块色块之间是卡片的白色底面（:data:`_PANEL_GAP`），不再画 1px 分隔线；关闭的
    通道整块换成 ``disabled_bg``，白缝与圆角保持原样。
    """
    surface = layout.panel_surface
    path = _rounded_rect(surface, _PANEL_RADIUS)
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setClipPath(path)
    fill = _panel_fill(index, enabled)
    gradient = QLinearGradient(surface.topLeft(), surface.bottomLeft())
    # 渐变只压在上半张，下半张保持纯底色：卡面缩放或高 DPI 取色时颜色稳定。
    gradient.setColorAt(0.0, _mix_color(fill, _SURFACE, 0.55 if enabled else 0.35))
    gradient.setColorAt(0.55, fill)
    gradient.setColorAt(1.0, fill)
    painter.fillPath(path, QBrush(gradient))
    # 顶部强调线裁在色块圆角里，左右两端跟着圆角收进去。
    accent = _accent(index) if enabled else _BORDER_STRONG
    painter.fillRect(
        QRectF(surface.left(), surface.top(), surface.width(), 2.0),
        accent,
    )
    # 贴缝一侧的内阴影：白缝看起来把两块色块切开，而不是并排贴在卡面上。
    seam_width = 8.0
    alpha = 0.10 if enabled else 0.06
    if index == 0:
        seam = QLinearGradient(
            surface.right() - seam_width, 0.0, surface.right(), 0.0
        )
        seam.setColorAt(0.0, _with_alpha(_TEXT, 0.0))
        seam.setColorAt(1.0, _with_alpha(_TEXT, alpha))
    else:
        seam = QLinearGradient(
            surface.left() + seam_width, 0.0, surface.left(), 0.0
        )
        seam.setColorAt(0.0, _with_alpha(_TEXT, 0.0))
        seam.setColorAt(1.0, _with_alpha(_TEXT, alpha))
    painter.fillRect(surface, QBrush(seam))
    painter.restore()


def _paint_value(
    painter: QPainter,
    label_rect: QRectF,
    box_rect: QRectF,
    label: str,
    value: float,
    index: int,
    enabled: bool,
) -> None:
    """一个值：左侧缩写 + 右侧数值框；关闭时标签与数值一起降到禁用色。"""
    painter.save()
    text_color = _TEXT if enabled else _DISABLED_TEXT
    painter.setFont(_value_label_font())
    painter.setPen(text_color)
    painter.drawText(label_rect, int(Qt.AlignCenter), label)

    pen_width = 1.5 if enabled else 1.0
    inset = pen_width / 2.0
    box = box_rect.adjusted(inset, inset, -inset, -inset)
    painter.setBrush(_SURFACE if enabled else _SURFACE_ALT)
    painter.setPen(
        QPen(_accent(index) if enabled else _BORDER_STRONG, pen_width)
    )
    painter.drawRoundedRect(box, 6.0, 6.0)

    font = _value_font()
    painter.setFont(font)
    painter.setPen(text_color)
    available = max(0.0, box_rect.width() - 12.0)
    text = QFontMetricsF(font).elidedText(
        f"{value:.2f}",
        Qt.ElideRight,
        available,
    )
    painter.drawText(
        box_rect.adjusted(6.0, 0.0, -6.0, 0.0),
        int(Qt.AlignCenter),
        text,
    )
    painter.restore()


def _paint_power_setting(
    painter: QPainter,
    box_rect: QRectF,
    text: str,
    index: int,
    enabled: bool,
) -> None:
    """最下面一行的顺序/间隔框：导出位图上画出与真实控件同形的框与值。

    页面上的真实下拉框/数值框会盖在这块绘制之上；导出位图没有控件，因此由这里
    补上同样的白底、强调色描边与居中文字。
    """
    painter.save()
    pen_width = 1.5 if enabled else 1.0
    inset = pen_width / 2.0
    box = box_rect.adjusted(inset, inset, -inset, -inset)
    painter.setBrush(_SURFACE if enabled else _SURFACE_ALT)
    painter.setPen(
        QPen(_accent(index) if enabled else _BORDER_STRONG, pen_width)
    )
    painter.drawRoundedRect(box, 6.0, 6.0)
    painter.setFont(_value_font())
    painter.setPen(_TEXT if enabled else _DISABLED_TEXT)
    painter.drawText(box_rect, int(Qt.AlignCenter), text)
    painter.restore()


def _paint_protection(
    painter: QPainter,
    label_rect: QRectF,
    indicator_rect: QRectF,
    label: str,
    checked: bool,
    index: int,
    enabled: bool,
    *,
    hovered: bool,
    focused: bool,
) -> None:
    """一个保护勾选框：左侧方块 + 右侧文字；关闭通道时整组降到禁用色。

    方块用通道强调色填满表示已勾选，未勾选只画描边；悬停只提亮描边，焦点在方块
    外侧画一圈主色框，键盘用户能看出当前停在哪个勾选框上。
    """
    painter.save()
    accent = _accent(index)
    text_color = _TEXT if enabled else _DISABLED_TEXT
    if checked:
        fill = accent if enabled else _BORDER_STRONG
        border = fill
    else:
        fill = _SURFACE if enabled else _SURFACE_ALT
        border = accent if hovered and enabled else _BORDER_STRONG
    pen_width = 1.5 if enabled else 1.0
    inset = pen_width / 2.0
    box = indicator_rect.adjusted(inset, inset, -inset, -inset)
    painter.setBrush(fill)
    painter.setPen(QPen(border, pen_width))
    painter.drawRoundedRect(box, 3.0, 3.0)

    if checked:
        tick = QPainterPath(
            QPointF(
                indicator_rect.left() + indicator_rect.width() * 0.26,
                indicator_rect.top() + indicator_rect.height() * 0.52,
            )
        )
        tick.lineTo(
            QPointF(
                indicator_rect.left() + indicator_rect.width() * 0.43,
                indicator_rect.top() + indicator_rect.height() * 0.70,
            )
        )
        tick.lineTo(
            QPointF(
                indicator_rect.left() + indicator_rect.width() * 0.75,
                indicator_rect.top() + indicator_rect.height() * 0.33,
            )
        )
        painter.setBrush(Qt.NoBrush)
        painter.setPen(
            QPen(
                QColor("#FFFFFF") if enabled else _SURFACE,
                1.9,
                Qt.SolidLine,
                Qt.RoundCap,
                Qt.RoundJoin,
            )
        )
        painter.drawPath(tick)

    if focused:
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(_PRIMARY, 1.5))
        painter.drawRoundedRect(
            indicator_rect.adjusted(-2.5, -2.5, 2.5, 2.5), 4.0, 4.0
        )

    painter.setFont(_protection_font())
    painter.setPen(text_color)
    painter.drawText(
        label_rect,
        int(Qt.AlignLeft | Qt.AlignVCenter),
        label,
    )
    painter.restore()


def _paint_calibration_toggle(
    painter: QPainter,
    rect: QRectF,
    *,
    marked: bool,
    enabled: bool,
    index: int,
    progress: float | None = None,
    hovered: bool = False,
    focused: bool = False,
    pressed: bool = False,
) -> None:
    """``Cal.`` 效率计算标记：白底细边的圆角小开关，按下后填色并发光。

    ``progress`` 是 0–1 的显示进度：控件切换时由卡片在 240 ms 内插值，导出位图
    不传时直接取终态。进度进行中会带一点轻微放大再回落，颜色、描边与辉光强度
    都按同一个进度连续变化；通道 ``OFF`` 时开关禁用，但已经标记的状态仍以灰阶
    保留，重新打开通道后恢复强调色。
    """
    value = 1.0 if marked else 0.0
    if progress is not None:
        value = min(1.0, max(0.0, float(progress)))
    accent = _accent(index) if enabled else _BORDER_STRONG
    idle_fill = _SURFACE if enabled else _SURFACE_ALT
    hover_fill = _mix_color(idle_fill, accent, 0.12)
    active_fill = accent if enabled else _BORDER_STRONG
    idle_text = accent if hovered and enabled else (
        _TEXT_MUTED if enabled else _DISABLED_TEXT
    )
    active_text = QColor("#FFFFFF") if enabled else _SURFACE
    idle_border = accent if hovered and enabled else _BORDER_STRONG
    active_border = _mix_color(accent, QColor("#FFFFFF"), 0.28)
    fill = hover_fill if pressed and value < 0.5 else idle_fill
    fill_top = _mix_color(fill, active_fill.lighter(112), value)
    fill_bottom = _mix_color(fill, active_fill.darker(112), value)
    border = _mix_color(idle_border, active_border, value)
    text_color = _mix_color(idle_text, active_text, value)
    pen_width = 1.0 + 0.3 * (value if enabled else 0.0)
    pulse = math.sin(math.pi * value) if 0.0 < value < 1.0 else 0.0
    scale = 1.0 + 0.05 * pulse
    if pressed:
        scale *= 0.97

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    if abs(scale - 1.0) > 1e-6:
        painter.translate(rect.center())
        painter.scale(scale, scale)
        painter.translate(-rect.center())

    # 外圈辉光：只随标记进度出现，越接近启用越亮，不额外画常驻阴影。
    if value > 0.01 and enabled:
        for grow, alpha in ((1.4, 0.20), (2.8, 0.12), (4.2, 0.06)):
            glow = _rounded_rect(
                rect.adjusted(-grow, -grow, grow, grow),
                _CALIBRATION_RADIUS + grow,
            )
            painter.fillPath(glow, _with_alpha(accent, alpha * value))

    inset = pen_width / 2.0
    body = rect.adjusted(inset, inset, -inset, -inset)
    path = _rounded_rect(body, _CALIBRATION_RADIUS - inset)
    gradient = QLinearGradient(body.topLeft(), body.bottomLeft())
    gradient.setColorAt(0.0, fill_top)
    gradient.setColorAt(1.0, fill_bottom)
    painter.fillPath(path, QBrush(gradient))
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(border, pen_width))
    painter.drawPath(path)

    # 启用态顶部一条很淡的高光，圆角小片的玻璃质感与滚筒同一族。
    if value > 0.01 and enabled:
        painter.save()
        painter.setClipPath(path)
        highlight = QRectF(body.left(), body.top(), body.width(), 1.0)
        painter.fillRect(highlight, _with_alpha(QColor("#FFFFFF"), 0.30 * value))
        painter.restore()

    if focused:
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(_PRIMARY, 1.5))
        painter.drawRoundedRect(
            rect.adjusted(-2.5, -2.5, 2.5, 2.5),
            _CALIBRATION_RADIUS + 2.0,
            _CALIBRATION_RADIUS + 2.0,
        )

    painter.setFont(_calibration_font())
    painter.setPen(text_color)
    painter.drawText(rect, int(Qt.AlignCenter), "Cal.")
    painter.restore()


def _mix_color(start: QColor, end: QColor, amount: float) -> QColor:
    """按 0–1 的比例混合两种颜色；比例越界时夹到端点。"""
    ratio = min(1.0, max(0.0, float(amount)))
    return QColor.fromRgbF(
        start.redF() + (end.redF() - start.redF()) * ratio,
        start.greenF() + (end.greenF() - start.greenF()) * ratio,
        start.blueF() + (end.blueF() - start.blueF()) * ratio,
        start.alphaF() + (end.alphaF() - start.alphaF()) * ratio,
    )


def _with_alpha(color: QColor, alpha: float) -> QColor:
    """同一颜色换一个 0–1 的透明度，用于逐层叠出辉光与内阴影。"""
    tinted = QColor(color)
    tinted.setAlphaF(min(1.0, max(0.0, float(alpha))))
    return tinted


def _selector_label_font(active: bool) -> QFont:
    """滚筒档位文字：当前档更大更重，邻档缩小；字距收紧接近参考的 Inter。"""
    font = QFont(card_status_font())
    font.setPointSizeF(9.0 if active else 6.0)
    font.setWeight(QFont.Weight.Black if active else QFont.Weight.DemiBold)
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, -0.2)
    return font


def _paint_mode_selector(
    painter: QPainter,
    rect: QRectF,
    mode: str,
    *,
    position: float | None = None,
    hovered: bool = False,
    focused: bool = False,
    pressed: bool = False,
    driver_available: bool = True,
) -> None:
    """竖直老虎机滚筒：OFF / DUT / Driver 三档上下滚动。

    外观按参考实现复刻：深色槽体、金属拉丝底、红色指示点、玻璃高光、内阴影。
    参考里三档绕圆心旋转，这里改成竖直方向的滚筒——当前档居中放大、白色发光，
    上下档缩小、变暗并柔化，滚动时连续插值。``position`` 是显示顺序的连续档位
    （0=OFF，1=DUT，2=Driver），不传时取 ``mode`` 的终态；导出位图因此总是画最终
    样子。点击取下一档、滚筒向上滚一档，因此显示顺序就是 :data:`CHANNEL_MODES`
    的顺序：OFF → DUT → Driver → OFF。档位文字不带编号，只占一行、垂直居中，
    并整体向左侧红点靠拢。``driver_available=False`` 时 Driver 档被划掉，循环
    也会跳过它。
    """
    if mode not in CHANNEL_MODES:
        raise ValueError(
            f"通道角色必须是 {' / '.join(CHANNEL_MODES)}，收到 {mode!r}"
        )
    index = CHANNEL_MODES.index(mode)
    position = float(index) if position is None else float(position)
    slot = rect.adjusted(0.75, 0.75, -0.75, -0.75)
    radius = _SELECTOR_RADIUS
    path = _rounded_rect(slot, radius)

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)

    # 卡面上的柔和外阴影：滚筒是深色实体，需要一点落影才不像贴纸。
    for grow, alpha in ((1.5, 0.12), (3.0, 0.07), (4.5, 0.035)):
        shadow = _rounded_rect(
            rect.adjusted(-grow, -grow + 1.0, grow, grow + 1.0),
            radius + grow,
        )
        painter.fillPath(shadow, _with_alpha(QColor("#0F172A"), alpha))

    body = QLinearGradient(slot.topLeft(), slot.bottomLeft())
    body.setColorAt(0.0, _SELECTOR_BODY.lighter(118))
    body.setColorAt(0.45, _SELECTOR_BODY)
    body.setColorAt(1.0, _SELECTOR_BODY_BOTTOM)
    painter.fillPath(path, QBrush(body))

    painter.save()
    painter.setClipPath(path)
    # 金属拉丝：参考实现是右侧一个重复锥形渐变的圆盘，这里用同心的锥形色带
    # 从槽体右侧扫过，只保留很低的对比度，避免抢走档位文字。
    disc_center = QPointF(slot.right() + slot.width() * 0.55, slot.center().y())
    cone = QConicalGradient(disc_center, 0.0)
    for step in range(36):
        tone = _SELECTOR_METAL if step % 2 == 0 else _SELECTOR_METAL_DARK
        cone.setColorAt(step / 36.0, tone)
    cone.setColorAt(1.0, _SELECTOR_METAL)
    painter.setOpacity(0.55)
    painter.fillRect(slot, QBrush(cone))
    painter.setOpacity(1.0)

    # 上下边缘的暗角：档位在进出槽体时逐渐没入黑暗，像真的滚筒。
    edge = QLinearGradient(slot.topLeft(), slot.bottomLeft())
    edge.setColorAt(0.0, QColor(0, 0, 0, 215))
    edge.setColorAt(0.18, QColor(0, 0, 0, 0))
    edge.setColorAt(0.82, QColor(0, 0, 0, 0))
    edge.setColorAt(1.0, QColor(0, 0, 0, 215))
    painter.fillRect(slot, QBrush(edge))

    # 三档沿竖直方向排布；position 连续变化时逐帧插值。用 -2..4 覆盖滚动时的
    # 上下越界档位，取模后仍然只画三档，因此 2→0 的循环没有视觉跳跃。
    if pressed:
        painter.translate(0.0, 0.8)
    row_height = _SELECTOR_ROW_HEIGHT
    # 文字整体向左侧红点靠拢：中心只比槽体中轴偏右 1 像素，左边缘贴近指示点辉光。
    text_center_x = slot.center().x() + 1.0
    text_width = slot.width() - 22.0
    for step in range(-2, 5):
        step_mode = CHANNEL_MODES[step % len(CHANNEL_MODES)]
        offset = step - position
        distance = abs(offset)
        if distance > 2.25:
            continue
        emphasis = max(0.0, 1.0 - distance)
        active = emphasis > 0.55
        alpha = 0.10 + 0.90 * (emphasis ** 1.45)
        if step_mode == "driver" and not driver_available:
            alpha *= 0.28
        scale_x = 1.0 - 0.08 * min(distance, 2.0)
        scale_y = 1.0 - 0.20 * min(distance, 2.0)
        center_y = slot.center().y() + offset * row_height
        if abs(center_y - slot.center().y()) > slot.height() * 0.62:
            continue

        painter.save()
        painter.translate(text_center_x, center_y)
        painter.scale(scale_x, scale_y)
        block = QRectF(-text_width / 2.0, -row_height / 2.0, text_width, row_height)

        # 档位文字不再带 01/02/03 编号，整行只放一个标签并垂直居中。
        label = CHANNEL_MODE_LABELS[step_mode]
        label_font = _selector_label_font(active)
        painter.setFont(label_font)
        label_rect = block
        label_color = _SELECTOR_TEXT if active else _SELECTOR_TEXT_IDLE
        if active:
            # 当前档的柔光：参考实现的 text-shadow: 0 0 20px rgba(255,255,255,.2)。
            painter.setOpacity(alpha * 0.18)
            painter.setPen(label_color)
            for dx, dy in ((0.0, 1.4), (1.2, 0.0), (-1.2, 0.0)):
                painter.drawText(
                    label_rect.translated(dx, dy),
                    int(Qt.AlignHCenter | Qt.AlignVCenter),
                    label,
                )
        # 邻档用多次微偏移叠出柔化；当前档只画一次，保持锐利。
        copies = 1 if active else 3
        painter.setPen(label_color)
        for copy in range(copies):
            painter.setOpacity(
                alpha * (1.0 if active else 0.42)
            )
            dx = 0.0 if copies == 1 else (copy - 1) * 0.8
            painter.drawText(
                label_rect.translated(dx, 0.0),
                int(Qt.AlignHCenter | Qt.AlignVCenter),
                label,
            )
        if step_mode == "driver" and not driver_available:
            painter.setOpacity(0.75)
            painter.setPen(QPen(_SELECTOR_TEXT_IDLE, 1.0))
            strike_y = block.center().y()
            painter.drawLine(
                QPointF(block.left() + block.width() * 0.14, strike_y),
                QPointF(block.left() + block.width() * 0.86, strike_y),
            )
        painter.restore()

    # 玻璃高光：135° 白色高光 → 透明 → 右下压暗，压在文字和暗角之上。
    glass = QLinearGradient(slot.topLeft(), slot.bottomRight())
    glass.setColorAt(0.0, QColor(255, 255, 255, 30))
    glass.setColorAt(0.50, QColor(255, 255, 255, 0))
    glass.setColorAt(1.0, QColor(0, 0, 0, 70))
    painter.fillPath(path, QBrush(glass))
    painter.restore()

    painter.setBrush(Qt.NoBrush)
    painter.setPen(
        QPen(
            _SELECTOR_BORDER_HOVER if hovered else _SELECTOR_BORDER,
            1.4,
        )
    )
    painter.drawPath(_rounded_rect(slot, radius))

    # 左侧红色指示点：参考实现 ::before 的 6px 圆点 + 三层辉光。
    dot = QPointF(slot.left() + 10.0, slot.center().y())
    for glow_radius, alpha in ((9.0, 0.10), (6.0, 0.18), (4.0, 0.32)):
        glow = QRadialGradient(dot, glow_radius)
        glow.setColorAt(0.0, _with_alpha(_SELECTOR_ACCENT, alpha))
        glow.setColorAt(1.0, _with_alpha(_SELECTOR_ACCENT, 0.0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(glow))
        painter.drawEllipse(dot, glow_radius, glow_radius)
    painter.setBrush(_SELECTOR_ACCENT)
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(dot, 2.2, 2.2)
    painter.setBrush(_with_alpha(QColor("#FFFFFF"), 0.75))
    painter.drawEllipse(dot - QPointF(0.6, 0.6), 0.7, 0.7)

    if focused:
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(_SELECTOR_FOCUS, 1.4))
        painter.drawPath(
            _rounded_rect(rect.adjusted(2.0, 2.0, -2.0, -2.0), radius - 1.0)
        )
    painter.restore()


def _paint_power_card(
    painter: QPainter,
    data: PowerSupplyCardData,
    *,
    reel_positions: Mapping[str, float] | None = None,
    hover_selector: str | None = None,
    focus_selector: str | None = None,
    pressed_selector: str | None = None,
    driver_available: bool = True,
    hover_protection: tuple[str, str] | None = None,
    focus_protection: tuple[str, str] | None = None,
    calibration_progress: Mapping[str, float] | None = None,
    hover_calibration: str | None = None,
    focus_calibration: str | None = None,
    pressed_calibration: str | None = None,
) -> None:
    """把整张卡画到 ``painter`` 上；控件与导出位图共用这一份绘制。

    ``reel_positions`` 是“通道 -> 显示顺序的连续档位（0=OFF，1=DUT，2=Driver）”，控件用它播
    700 ms 的滚筒滚动；不传时取数据的终态，导出位图因此总是画最终样子。
    ``calibration_progress`` 同理是“通道 -> 0–1 的标记进度”，不传时按数据终态。
    """
    layout = power_card_layout()
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    painter.setClipPath(_rounded(layout.card))
    painter.fillPath(_rounded(layout.card), _SURFACE)

    for index, channel_layout in enumerate(layout.channels):
        channel = data.channels[index]
        _paint_channel_panel(painter, channel_layout, index, channel.enabled)

    # 两块色块之间是卡片白底（白缝），不再画中央分隔线；顶部正中由设备码铭牌盖住。

    _paint_title(painter, data, layout.title)

    for index, channel_layout in enumerate(layout.channels):
        channel = data.channels[index]
        _paint_mode_selector(
            painter,
            channel_layout.mode_selector,
            channel.mode,
            position=(reel_positions or {}).get(channel.channel),
            hovered=hover_selector == channel.channel,
            focused=focus_selector == channel.channel,
            pressed=pressed_selector == channel.channel,
            driver_available=driver_available,
        )
        _paint_calibration_toggle(
            painter,
            channel_layout.calibration_toggle,
            marked=channel.efficiency_calibration_enabled,
            enabled=channel.enabled,
            index=index,
            progress=(calibration_progress or {}).get(channel.channel),
            hovered=hover_calibration == channel.channel,
            focused=focus_calibration == channel.channel,
            pressed=pressed_calibration == channel.channel,
        )
        values = (channel.voltage_set, channel.current_set)
        for value_index, (label_rect, box_rect) in enumerate(
            zip(channel_layout.value_labels, channel_layout.value_boxes)
        ):
            _paint_value(
                painter,
                label_rect,
                box_rect,
                _VALUE_TEXTS[value_index],
                values[value_index],
                index,
                channel.enabled,
            )
        for kind_index, kind in enumerate(PROTECTION_KINDS):
            _paint_protection(
                painter,
                channel_layout.protection_labels[kind_index],
                channel_layout.protection_indicators[kind_index],
                _PROTECTION_TEXTS[kind_index],
                channel.protection_enabled(kind),
                index,
                channel.enabled,
                hovered=hover_protection == (channel.channel, kind),
                focused=focus_protection == (channel.channel, kind),
            )
        # 最下面一行的两个标签；下拉框与间隔输入框是真实子控件，自己绘制框体。
        painter.setFont(_protection_font())
        painter.setPen(_TEXT if channel.enabled else _DISABLED_TEXT)
        for label_rect, text in zip(channel_layout.power_labels, ("顺序", "间隔")):
            painter.drawText(label_rect, int(Qt.AlignCenter), text)
        order_text = (
            str(channel.power_order)
            if channel.power_order is not None
            else "—"
        )
        for box_rect, text in zip(
            channel_layout.power_controls,
            (order_text, f"{channel.power_delay_s:.2f}"),
        ):
            _paint_power_setting(
                painter, box_rect, text, index, channel.enabled
            )

    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(_BORDER, 1.0))
    painter.drawPath(_rounded(layout.card, 0.5))
    painter.restore()


def _device_pixel_ratio(value: float) -> float:
    """屏幕像素比规整成正的有限数；拿不到时按 1.0 处理（只影响清晰度）。"""
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(ratio) or ratio <= 0.0:
        return 1.0
    return ratio


def render_power_card(
    data: PowerSupplyCardData,
    *,
    device_pixel_ratio: float = 1.0,
    driver_available: bool = True,
) -> QPixmap:
    """按一份卡片数据渲染完整正面（透明底，不含投影），用于预览或静态导出。

    逻辑尺寸始终是 :data:`POWER_CARD_WIDTH` × :data:`POWER_CARD_HEIGHT`；高 DPI 只
    放大物理像素。``driver_available`` 控制 Driver 档是否可读（只影响滚筒外观，
    不改数据）。必须在 GUI 线程、创建 ``QApplication`` 之后调用。
    """
    if not isinstance(data, PowerSupplyCardData):
        raise TypeError(f"data 必须是 PowerSupplyCardData，收到 {data!r}")
    ratio = _device_pixel_ratio(device_pixel_ratio)
    pixmap = QPixmap(
        max(1, round(POWER_CARD_WIDTH * ratio)),
        max(1, round(POWER_CARD_HEIGHT * ratio)),
    )
    pixmap.fill(Qt.transparent)
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    try:
        _paint_power_card(painter, data, driver_available=driver_available)
    finally:
        painter.end()
    return pixmap
