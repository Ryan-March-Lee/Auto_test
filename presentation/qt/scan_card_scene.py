"""“查找设备”卡面与等待牌堆的共享场景：Widgets 与 Quick 读取同一份画法与时间轴。

这里集中三样东西：

- 等待动画的时间常量与纯函数（:func:`wait_open_amounts_at` / :func:`wait_poses_at`）：
  Widgets 的 :class:`presentation.qt.scan_card.ScanWaitStack` 与 QML 的 ``WaitDeckPainted``
  都读它，摊开、停顿、捻牌、叠回每一刻一致；
- 卡面绘制（:func:`paint_scan_card`）、牌背与整叠牌的预渲染（:func:`render_wait_sprites`），
  以及标题光晕与卡面位图的生成：Widgets 的 ``ScanPromptCard`` 与 QML 的
  ``ScanCardPainted`` 调同一份；
- 实际被跨模块消费的入口以公开名导出（:func:`render_card_face`、
  :func:`render_wait_sprites`、``WAIT_SPRITE_PAD`` 等），内部辅助保持模块私有。

本模块只画画面与算时间：不持有 ``QWidget``、不连信号、不读页面状态，也不导入宿主模块
:mod:`presentation.qt.scan_card`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

from .photon_card import (
    ACCENT,
    ACCENT_BLUE,
    EDGE,
    INDIGO,
    VIOLET,
    WHITE,
    alpha,
    glow_pen,
    paint_photon_face,
    paint_photon_particles,
    render_photon_card,
    triangle,
)
from .theme import CARD_RADIUS, FONT_FAMILIES, TOKENS

__all__ = [
    "CardPose",
    "CARD_EDGE_WIDTH",
    "CARD_TEXT",
    "CYBER_PERIOD_MS",
    "HIGHLIGHT_GAP",
    "SHADOW_LAYERS",
    "SUBTITLE_HIGHLIGHT",
    "SUBTITLE_LETTER_SPACING",
    "SUBTITLE_PIXEL_SIZE",
    "SUBTITLE_TEXT",
    "TITLE_LETTER_SPACING",
    "TITLE_PIXEL_SIZE",
    "WAIT_CYCLE_MS",
    "WAIT_FAN_MS",
    "WAIT_FAN_PIVOT",
    "WAIT_FAN_STAGGER_MS",
    "WAIT_FAN_STEP_DEG",
    "WAIT_FRAME_MS",
    "WAIT_HOLD_MS",
    "WAIT_PAUSE_MS",
    "WAIT_RIPPLE_LIFT",
    "WAIT_RIPPLE_MS",
    "WAIT_RIPPLE_STAGGER_MS",
    "WAIT_SPRITE_PAD",
    "WAIT_STACK_CARDS",
    "WAIT_STACK_HEIGHT",
    "WAIT_STACK_WIDTH",
    "paint_card_back",
    "paint_card_particles",
    "paint_scan_card",
    "render_card_face",
    "render_title_halo",
    "render_wait_sprites",
    "wait_open_amounts_at",
    "wait_poses_at",
]

# ---- 从 photon_card 借用的短名字 ----------------------------------------------
#
# 卡面配色、绿色光晕、四角角标与粒子都集中在 :mod:`presentation.qt.photon_card`：
# “查找设备”按钮、等待牌堆最上面那张牌与发牌牌背共用同一张绿色光子卡面。这里保留模块
# 内原来的短名字，读起来仍是“本模块的一套配色”。
_ACCENT = ACCENT
_ACCENT_BLUE = ACCENT_BLUE
_INDIGO = INDIGO
_VIOLET = VIOLET
_WHITE = WHITE
#: ``rgba(255, 255, 255, 0.1)`` 的卡面描边（宽度见 :data:`CARD_EDGE_WIDTH`）。
_EDGE = EDGE
_alpha = alpha
_glow_pen = glow_pen
_triangle = triangle
_paint_card_face = paint_photon_face
_paint_card_particles = paint_photon_particles
_render_card_face = render_photon_card

# ---- 尺寸 ----

#: 卡片外沿那道描边的宽度：深色卡面压在浅色页面背景上，原来是 2px，线太细、轮廓几乎看不出来，
#: 这里加粗到 3px（颜色不变，仍是那层很淡的白）。
CARD_EDGE_WIDTH = 3.0

# ---- 等待动画 ----------------------------------------------------------------

#: 扫描期间那一叠卡的张数：只是动画，与这次真正查到几台设备无关。
WAIT_STACK_CARDS = 7
#: 扇形展开时相邻两张卡相差的角度（度）。7 张卡因此摊开约 ±15.6°，每张之间留得开，
#: 又不至于把两边的卡推出舞台。
WAIT_FAN_STEP_DEG = 5.2
#: 扇形的转轴在卡片中心正下方多远（px）：卡片绕它转，于是横向错开、上沿略低，
#: 像手里摊开的一把牌。转轴越远，同样的角度错得越多。
WAIT_FAN_PIVOT = 260.0
#: 相邻两张开始摊开的间隔：最上面那张所在的右半边与它同步转开，左半边的牌由内到外
#: 一张接一张跟上（叠回时反过来，由外向内先收）。右半边必须同步：它们压在最上面那张
#: 下面，转开的比例与摊满时一致，才不会有一张从它的右边或上边探出去。
WAIT_FAN_STAGGER_MS = 45
#: 整段摊开（或叠回）的时间；一张卡自己的时长，是它减去最靠外那张晚起步的错开量。
WAIT_FAN_MS = 520
#: 摊开之后停一下，让“扇形”这个形状被看清。
WAIT_HOLD_MS = 720
#: 停顿里那道“捻牌”的波纹：每张卡按顺序从扇面上抬起来一点再落回去，从一侧传到另一侧
#: （只上下抬 :data:`WAIT_RIPPLE_LIFT`，不改扇形角度，才不会撑出舞台）。
WAIT_RIPPLE_MS = 240
WAIT_RIPPLE_STAGGER_MS = 70
WAIT_RIPPLE_LIFT = 8.0
#: 叠回原样之后再停一下，然后开始下一轮。
WAIT_PAUSE_MS = 380
#: 一轮完整动画：摊开 → 停一下并捻过一遍 → 叠回 → 停一下。
WAIT_CYCLE_MS = (
    WAIT_FAN_MS + WAIT_HOLD_MS + WAIT_FAN_MS + WAIT_PAUSE_MS
)

# ---- 等待动画的舞台 ----------------------------------------------------------

#: 等待动画的舞台：比卡片宽不少，整把扇形才摊得开。最外那张卡转到自己的角度时，
#: 轴对齐包围盒不能超出舞台（舞台之外会被结果区上沿裁掉）；各边再留一点给抗锯齿。
#: 高度按扇形竖直范围（约 ±168）收在 340：舞台下方多出来的空白越少，“正在查找设备”
#: 那行灰字离按钮越近，页面也给下方的结果卡片留出更多位置。
WAIT_STACK_WIDTH = 420
WAIT_STACK_HEIGHT = 340
#: 越靠后的卡压得越暗：一叠牌因此有前亮后暗的层次。
_WAIT_DIM = (0, 20, 36, 52, 66, 78, 90)
#: 卡与卡之间的投影（预渲染的那张图四边各留出的空白，以及向下偏移的像素）。
_WAIT_SHADOW_PAD = 12
_WAIT_SHADOW_DROP = 3
#: 整张卡的预渲染图（:func:`_render_wait_sprite`）四边各留多少：与投影那张图一致，
#: 暗缝、亮边与投影都画在里面，旋转着整张贴上去时不会被裁掉。
_WAIT_SPRITE_PAD = _WAIT_SHADOW_PAD
#: 等待动画里每张卡的“亮边 + 暗缝”：外圈一道贴边的暗缝负责把叠在一起的深色卡分开，
#: 里圈一道更亮的白边勾出卡片轮廓（沿轮廓往里收 :data:`_WAIT_RIM_INSET` 再描）。
#: 两道加起来不到 3px，不改变卡片的大小。
_WAIT_CREASE_WIDTH = 2.0
_WAIT_CREASE_ALPHA = 120
_WAIT_RIM_INSET = 1.0
_WAIT_EDGE_WIDTH = 1.4
_WAIT_EDGE_ALPHA = 0.30

#: 卡片上的文案：正中是渐变大字，底边一行副标题（高亮词单独上渐变）。
CARD_TEXT = "查找设备"
SUBTITLE_TEXT = "网段内"
SUBTITLE_HIGHLIGHT = "全部仪器"

TITLE_PIXEL_SIZE = 28
SUBTITLE_PIXEL_SIZE = 12
TITLE_LETTER_SPACING = 4.0
SUBTITLE_LETTER_SPACING = 2.0
#: ``.highlight`` 的 ``margin-left: 5px``。
HIGHLIGHT_GAP = 5.0

# ---- 配色 --------------------------------------------------------------------
#
# 深色卡面本身的配色在 :mod:`presentation.qt.photon_card`（按钮、等待牌堆最上面那张
# 与发牌牌背共用）；这里只留卡片文案自己的颜色。

#: ``rgba(255, 255, 255, 0.6)`` 的副标题。
_SUBTITLE_COLOR = QColor(255, 255, 255, 153)

# ---- 环境动效与绘制代价 ----

#: 等待动画的帧间隔（约 60fps）。静态层已经预渲染成一张图，每帧只剩旋转着贴，
#: 60fps 才吃得下；扫描等待时用户一直盯着这一叠牌，30fps 本身也读得出顿挫。
WAIT_FRAME_MS = 16
#: ``lineGrow`` 3s、``scanMove`` 2s；粒子相位在 :data:`photon_card.PARTICLE_PERIOD_MS`。
_CYBER_PERIOD_MS = 3000
_SCAN_PERIOD_MS = 2000

#: 横向光带：(纵向位置占比, 是否从左端起, 动画延迟秒数)，对应四个 ``.cyber-lines span``。
_CYBER_LINES = (
    (0.20, True, 0.0),
    (0.40, False, 1.0),
    (0.60, True, 2.0),
    (0.80, False, 1.5),
)
#: 外发光（``0 0 20px rgba(0, 0, 0, 0.3)``）用几层逐渐收窄的描边叠出来。
_SHADOW_LAYERS = 5
#: 标题光晕的预渲染图四周多留的像素：9px 描边会溢出字形包围盒。
_HALO_PAD = 10


def _ease_in_out_cubic(phase: float) -> float:
    """``cubic-bezier`` 那一档缓入缓出：一张卡起步与收尾都放慢，转起来才不像急停。"""
    phase = max(0.0, min(1.0, phase))
    if phase < 0.5:
        return 4.0 * phase * phase * phase
    return 1.0 - ((-2.0 * phase + 2.0) ** 3) / 2.0


@dataclass(frozen=True)
class _CardPose:
    """等待动画里一张卡的位置：相对舞台中心的偏移，以及绕自己中心转过的角度（度）。"""

    x: float
    y: float
    angle: float

    def is_stacked(self) -> bool:
        """是否就是“叠在牌堆里”的那一格（扇形收拢、整叠复原）。"""
        return self.x == 0.0 and self.y == 0.0 and self.angle == 0.0


def wait_open_amounts_at(elapsed_ms: float) -> tuple[float, ...]:
    """等待动画里这一刻每张卡各自摊开了多少（0 是叠在牌堆里，1 是扇形上自己的位置）。

    第 0 项是最上面那张（落笔最晚）。它和压在它下面的右半边几张一起转开：这几张
    本来就叠在它的边上，比例与摊满时一致，任何时刻都不会有一张从它的右边或上边
    探出去（那看起来就像下层卡压到了最上面那张）。正中间那张角度始终是 0，跟谁同步
    都一样；左半边的牌按离中间那张的远近依次错开，牌因此还是一张张摊开的。
    叠回时反过来：左半边由外向内先收，最上面那一组最后收起。整轮的最后一段是停顿，
    所有项都回到 0。

    这段时间轴是纯函数：Widgets 的 :class:`ScanWaitStack` 与 QML 的等待牌堆都读它，
    两边因此摊开、停顿、叠回、再停的每一刻都一致。
    """
    elapsed = float(elapsed_ms) % WAIT_CYCLE_MS
    centre_slot = (WAIT_STACK_CARDS - 1) // 2
    outer_count = WAIT_STACK_CARDS - 1 - centre_slot
    # 每张卡自己走完的时长一样长，只有起步时刻错开，牌才是一张张摊开、一张张收起的；
    # 最靠外那张晚起步多少，每张卡就走短多少，整段摊开 / 叠回仍正好是 WAIT_FAN_MS。
    span = WAIT_FAN_MS - outer_count * WAIT_FAN_STAGGER_MS
    close_start = WAIT_FAN_MS + WAIT_HOLD_MS
    amounts = []
    for index in range(WAIT_STACK_CARDS):
        # 右半边（含最上面那张与中间那张）的 rank 是 0，永远走在最前面；左半边的
        # 牌由内到外 rank 1、2、3，摊开时依次晚一点起步，叠回时依次早一点收。
        rank = max(0, index - centre_slot)
        open_delay = rank * WAIT_FAN_STAGGER_MS
        close_delay = (outer_count - rank) * WAIT_FAN_STAGGER_MS
        if elapsed < WAIT_FAN_MS:
            local = elapsed - open_delay
            amount = _ease_in_out_cubic(local / span) if local > 0.0 else 0.0
        elif elapsed < close_start:
            amount = 1.0
        elif elapsed < close_start + WAIT_FAN_MS:
            local = elapsed - close_start - close_delay
            amount = 1.0 if local <= 0.0 else 1.0 - _ease_in_out_cubic(local / span)
        else:
            amount = 0.0
        amounts.append(max(0.0, min(1.0, amount)))
    return tuple(amounts)


def wait_poses_at(elapsed_ms: float) -> tuple[_CardPose, ...]:
    """等待动画里这一刻每张卡的位置与角度（第 0 项是最上面那张）。

    扇形以中间那张（角度始终为 0）为准对称摊开：卡片绕 :data:`WAIT_FAN_PIVOT` 下方的
    转轴转，因此左右错开、上沿略低，像手里摊开的一把牌。停顿里的“捻牌”波纹只把卡向上
    抬一点，不改变扇形角度（再转就撑出舞台了）。与 :func:`wait_open_amounts_at` 一样是
    纯函数，Widgets 与 QML 共用。
    """
    elapsed = float(elapsed_ms) % WAIT_CYCLE_MS
    poses = []
    # 整叠牌以中间那张为准对称摊开：扇形中心正对最上面那张的落点，两边各露出几张，
    # 不会整把牌都歪向一侧。
    centre_slot = (WAIT_STACK_CARDS - 1) / 2.0
    for index, amount in enumerate(wait_open_amounts_at(elapsed)):
        angle = (centre_slot - index) * WAIT_FAN_STEP_DEG * amount
        radians = math.radians(angle)
        start = WAIT_FAN_MS + (WAIT_STACK_CARDS - 1 - index) * WAIT_RIPPLE_STAGGER_MS
        local = (elapsed - start) / WAIT_RIPPLE_MS
        lift = WAIT_RIPPLE_LIFT * math.sin(math.pi * local) if 0.0 < local < 1.0 else 0.0
        poses.append(
            _CardPose(
                x=WAIT_FAN_PIVOT * math.sin(radians),
                y=WAIT_FAN_PIVOT * (1.0 - math.cos(radians)) - lift,
                angle=angle,
            )
        )
    return tuple(poses)


@lru_cache(maxsize=6)
def _card_font(pixel_size: int, weight: int, letter_spacing: float) -> QFont:
    """卡片上的一档字体：字号按原效果的 px 给，字距用绝对间距（``letter-spacing``）。"""
    font = QFont()
    font.setFamilies(list(FONT_FAMILIES))
    font.setPixelSize(int(pixel_size))
    font.setWeight(QFont.Weight(weight))
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, float(letter_spacing))
    return font


@lru_cache(maxsize=8)
def _text_path(text: str, pixel_size: int, weight: int, spacing: float) -> QPainterPath:
    """一行文字的填充路径（左边界与基线为原点）：排一次版，之后按需平移着画。

    每帧都调 ``QPainterPath.addText`` 等于每帧重排一次版，光是卡片上的两行字就够把
    30fps 吃掉；路径只跟文字与字体有关，因此缓存下来。
    """
    font = _card_font(pixel_size, weight, spacing)
    path = QPainterPath()
    path.addText(0.0, QFontMetricsF(font).ascent(), font, text)
    return path


def _render_title_halo(text: str, ratio: float) -> QPixmap:
    """把标题的外发光预渲染成一张位图（四周留出描边溢出的余量）。

    光晕是拿粗描边笔「描」字形轮廓画出来的，而描轮廓是这条绘制链里最贵的一步：每帧都描
    两遍会占掉一半的帧时间。它只跟文字与字体有关，于是画一次、之后整张贴上去。
    """
    path = _text_path(
        text, TITLE_PIXEL_SIZE, QFont.Weight.ExtraBold.value, TITLE_LETTER_SPACING
    )
    box = path.boundingRect()
    width = int(math.ceil(box.width())) + 2 * _HALO_PAD
    height = int(math.ceil(box.height())) + 2 * _HALO_PAD
    pixmap = QPixmap(
        QSize(max(1, round(width * ratio)), max(1, round(height * ratio)))
    )
    pixmap.fill(Qt.transparent)
    # 带 dpr 的画布由 Qt 换算成逻辑坐标，这里不再自己缩放一次。
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.translate(_HALO_PAD - box.left(), _HALO_PAD - box.top())
    painter.setBrush(Qt.NoBrush)
    painter.setPen(_glow_pen(_alpha(_ACCENT, 0.10), 9.0))
    painter.drawPath(path)
    painter.setPen(_glow_pen(_alpha(_ACCENT, 0.22), 4.0))
    painter.drawPath(path)
    painter.end()
    return pixmap


def _diagonal_gradient(box: QRectF) -> QLinearGradient:
    """45° 渐变（``linear-gradient(45deg, …)``）：从左下往右上。"""
    return QLinearGradient(box.bottomLeft(), box.topRight())


def _horizontal_gradient(box: QRectF) -> QLinearGradient:
    """90° 渐变（``linear-gradient(90deg, …)``）：从左往右。"""
    return QLinearGradient(box.topLeft(), box.topRight())


# ---- 整张卡面的绘制：按钮本体与 QML 绘制项共用同一份 --------------------------


def paint_scan_card(
    painter: QPainter,
    card: QRectF,
    *,
    face: QPixmap,
    halo: QPixmap,
    ambient: float,
    particle: float,
    hover: float,
    text: str = CARD_TEXT,
    focus_visible: bool = False,
) -> None:
    """把“查找设备”卡片整张画出来：卡面 → 光带 / 扫描线 / 粒子 → 两行字 → 高光 → 描边。

    Widgets 的 :class:`ScanPromptCard` 与 QML 的 ``ScanCardPainted`` 都调用这一个函数：
    卡面与标题光晕两张预渲染位图由调用方给（它们只在尺寸与屏幕像素比变化时重建），
    四条光带、扫描线、六个粒子、渐变标题与副标题、斜向高光和 3px 卡片描边都在这里一次
    画完。``ambient``（0..1，3s 一轮的光带 / 扫描线相位）、``particle``（0..1，2s 一轮）
    与 ``hover``（0..1，两行字的淡出）都是“这一刻走到哪了”，不决定画法。

    投影要露在卡片外面，不属于这张图：按钮把它画在同级装饰层上，QML 则按自己的卡片
    投影画（见 ``QuickCardShadow``）。
    """
    if card.isEmpty():
        return
    silhouette = QPainterPath()
    silhouette.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
    painter.drawPixmap(QPointF(card.left(), card.top()), face)
    painter.save()
    # ``overflow: hidden``：卡片里的装饰一律裁在圆角内。
    painter.setClipPath(silhouette)
    _paint_cyber_lines(painter, card, ambient)
    _paint_scan_line(painter, card, ambient)
    _paint_card_particles(painter, card, particle)
    _paint_card_text(painter, card, halo, hover, text)
    _paint_card_glare(painter, card)
    painter.restore()

    painter.setPen(QPen(_EDGE, CARD_EDGE_WIDTH))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(silhouette)

    if focus_visible:
        # 焦点框画在卡片里侧：按钮就是卡片，没有外面那一圈可以落笔。
        ring = card.adjusted(1.5, 1.5, -1.5, -1.5)
        painter.setPen(QPen(QColor(TOKENS["primary"]), 2.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(ring, CARD_RADIUS - 1.5, CARD_RADIUS - 1.5)


def _paint_cyber_lines(painter: QPainter, card: QRectF, ambient: float) -> None:
    """四条横向光带：``scaleX`` 从中间向两端长出去再收回来（``lineGrow``）。"""
    painter.setPen(Qt.NoPen)
    period = _CYBER_PERIOD_MS / 1000.0
    for ratio, from_left, delay in _CYBER_LINES:
        # 每条光带都有自己的延迟：同一条 3s 时间轴错开起步。
        phase = ((ambient * period - delay) % period) / period
        grow = _triangle(phase)
        if grow <= 0.0:
            continue
        width = card.width() * grow
        y = card.top() + card.height() * ratio
        left = card.left() if from_left else card.right() - width
        gradient = QLinearGradient(left, y, left + width, y)
        gradient.setColorAt(0.0, _alpha(_INDIGO, 0.0))
        gradient.setColorAt(0.5, _alpha(_INDIGO, 0.2 * grow))
        gradient.setColorAt(1.0, _alpha(_INDIGO, 0.0))
        painter.setBrush(gradient)
        painter.drawRect(QRectF(left, y, width, 1.0))


def _paint_scan_line(painter: QPainter, card: QRectF, ambient: float) -> None:
    """一条自上而下扫过的扫描线（``scanMove`` 2s 一轮）。"""
    phase = (ambient * _CYBER_PERIOD_MS / _SCAN_PERIOD_MS) % 1.0
    offset = (phase * 2.0 - 1.0) * card.height()
    band = QRectF(card.left(), card.top() + offset, card.width(), card.height())
    gradient = QLinearGradient(band.topLeft(), band.bottomLeft())
    gradient.setColorAt(0.0, _alpha(_INDIGO, 0.0))
    gradient.setColorAt(0.5, _alpha(_INDIGO, 0.1))
    gradient.setColorAt(1.0, _alpha(_INDIGO, 0.0))
    painter.setPen(Qt.NoPen)
    painter.setBrush(gradient)
    painter.drawRect(band)


def _paint_card_text(
    painter: QPainter, card: QRectF, halo: QPixmap, hover: float, text: str
) -> None:
    """卡片上的两行字：悬停时淡出（鼠标移开再一起淡回来）。"""
    fade = max(0.0, min(1.0, float(hover)))
    opacity = painter.opacity() * (1.0 - fade)
    if opacity <= 0.0:
        return
    painter.save()
    painter.setOpacity(opacity)
    _paint_title(painter, card, halo, text)
    _paint_subtitle(painter, card)
    painter.restore()


def _paint_title(
    painter: QPainter, card: QRectF, halo: QPixmap, text: str
) -> None:
    """卡片正中的渐变大字：字形墨迹盒的重心就是卡片中心，带一层青绿光晕。"""
    path = _text_path(
        text or CARD_TEXT, TITLE_PIXEL_SIZE, QFont.Weight.ExtraBold.value, TITLE_LETTER_SPACING
    )
    box = path.boundingRect()
    left = card.center().x() - box.center().x()
    top = card.center().y() - box.center().y()

    # ``drop-shadow(0 0 15px rgba(0, 255, 170, 0.3))``：预渲染好的光晕垫在字下面。
    painter.drawPixmap(QPointF(left - _HALO_PAD, top - _HALO_PAD), halo)

    painter.save()
    painter.translate(left, top)
    gradient = _diagonal_gradient(box)
    gradient.setColorAt(0.0, _ACCENT)
    gradient.setColorAt(1.0, _ACCENT_BLUE)
    painter.setPen(Qt.NoPen)
    painter.setBrush(gradient)
    painter.drawPath(path)
    painter.restore()


def _paint_subtitle(painter: QPainter, card: QRectF) -> None:
    """底边一行小字与它的高亮词：``bottom: 40px`` 再下移 30px。"""
    spacing = SUBTITLE_LETTER_SPACING
    plain = _card_font(SUBTITLE_PIXEL_SIZE, QFont.Weight.Normal.value, spacing)
    plain_path = _text_path(
        SUBTITLE_TEXT, SUBTITLE_PIXEL_SIZE, QFont.Weight.Normal.value, spacing
    )
    highlight_path = _text_path(
        SUBTITLE_HIGHLIGHT, SUBTITLE_PIXEL_SIZE, QFont.Weight.Bold.value, spacing
    )
    plain_width = QFontMetricsF(plain).horizontalAdvance(SUBTITLE_TEXT)
    highlight_width = QFontMetricsF(plain).horizontalAdvance(SUBTITLE_HIGHLIGHT)
    total = plain_width + HIGHLIGHT_GAP + highlight_width
    left = card.center().x() - total / 2.0
    top = card.bottom() - 40.0 + 30.0 - QFontMetricsF(plain).height()

    painter.save()
    painter.translate(left, top)
    painter.setPen(Qt.NoPen)
    painter.setBrush(_SUBTITLE_COLOR)
    painter.drawPath(plain_path)
    painter.translate(plain_width + HIGHLIGHT_GAP, 0.0)
    gradient = _horizontal_gradient(highlight_path.boundingRect())
    gradient.setColorAt(0.0, _INDIGO)
    gradient.setColorAt(1.0, _VIOLET)
    painter.setBrush(gradient)
    painter.drawPath(highlight_path)
    painter.restore()


def _paint_card_glare(painter: QPainter, card: QRectF) -> None:
    """斜向扫过的一道镜面高光（``linear-gradient(125deg, …)``）。"""
    radians = math.radians(125.0)
    dx, dy = math.sin(radians), -math.cos(radians)
    half = (abs(card.width() * dx) + abs(card.height() * dy)) / 2.0
    center = card.center()
    start = QPointF(center.x() - dx * half, center.y() - dy * half)
    end = QPointF(center.x() + dx * half, center.y() + dy * half)
    gradient = QLinearGradient(start, end)
    for position, alpha in (
        (0.00, 0.00),
        (0.45, 0.05),
        (0.50, 0.10),
        (0.55, 0.05),
        (1.00, 0.00),
    ):
        gradient.setColorAt(position, _alpha(_WHITE, alpha))
    painter.setPen(Qt.NoPen)
    painter.setBrush(gradient)
    painter.drawRect(card)


# ---- 牌背（等待动画下层的卡）：更安静的斜纹 ----------------------------------


def paint_card_back(painter: QPainter, card: QRectF) -> None:
    """牌背：斜向细纹 + 一圈内框 + 正中一个小菱形，全是压得很低的装饰。

    等待动画里只有最上面那张是“查找设备”的卡面，下面几张都是牌背。牌背要能一眼看出
    是另一张牌，但又不能比正面还热闹：这里只给一层几乎看不见的斜纹、一道细内框和一个
    小菱形，叠成扇形时靠 :data:`_WAIT_DIM` 越压越暗。调用方负责先按圆角裁好。
    """
    painter.save()
    # 45° 斜纹：剪在卡片圆角里，间距 16px、白 7% 左右，只当纹理看。
    painter.setPen(QPen(QColor(255, 255, 255, 18), 1.0))
    step = 16.0
    height = card.height()
    x = card.left() - height
    while x < card.right() + height:
        painter.drawLine(QPointF(x, card.bottom()), QPointF(x + height, card.top()))
        x += step
    # 内框：与正面四角的角标呼应，是一条完整的细边。
    frame = card.adjusted(10.0, 10.0, -10.0, -10.0)
    painter.setPen(QPen(_alpha(_ACCENT_BLUE, 0.30), 1.2))
    painter.setBrush(Qt.NoBrush)
    radius = max(1.0, CARD_RADIUS - 6.0)
    painter.drawRoundedRect(frame, radius, radius)
    # 正中一个小菱形，给牌背一个可读的中心。
    centre = card.center()
    reach = 13.0
    diamond = QPainterPath()
    diamond.moveTo(centre.x(), centre.y() - reach)
    diamond.lineTo(centre.x() + reach, centre.y())
    diamond.lineTo(centre.x(), centre.y() + reach)
    diamond.lineTo(centre.x() - reach, centre.y())
    diamond.closeSubpath()
    painter.setPen(QPen(_alpha(_ACCENT, 0.45), 1.4))
    painter.drawPath(diamond)
    painter.setPen(Qt.NoPen)
    painter.setBrush(_alpha(_ACCENT, 0.55))
    painter.drawEllipse(centre, 2.2, 2.2)
    painter.restore()


@lru_cache(maxsize=4)
def _render_card_back(width: int, height: int, ratio: float) -> QPixmap:
    """牌背的预渲染图：渐变卡面 + 斜纹、内框与小菱形，不带正面的光晕与角标。

    等待动画里压在最上面那张下面的卡只露出窄窄一条；如果它们也带着完整的卡面动效，
    7 张叠在一起时那些重复的光晕就会连成一片，看着像糊在一起。牌背只留卡片本身的
    形状、明暗与一层很安静的纹样，边缘由亮边和暗缝交代。
    """
    size = QSize(max(1, round(width * ratio)), max(1, round(height * ratio)))
    pixmap = QPixmap(size)
    pixmap.fill(Qt.transparent)
    # 带 dpr 的画布由 Qt 换算成逻辑坐标，这里不再自己缩放一次。
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    card = QRectF(0.0, 0.0, float(width), float(height))
    silhouette = QPainterPath()
    silhouette.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
    painter.setClipPath(silhouette)
    _paint_card_face(painter, card)
    paint_card_back(painter, card)
    painter.end()
    return pixmap


@lru_cache(maxsize=4)
def _render_card_shadow(width: int, height: int, ratio: float) -> QPixmap:
    """等待动画里卡与卡之间的那层投影：预渲染一次，每帧只平移着贴。

    投影本来就画在卡片外面，而舞台上的卡是自由摆放的，所以这张图比卡面四边各大
    :data:`_WAIT_SHADOW_PAD`。几层由内向外收窄的深色描边叠出一圈柔边（Qt 没有
    便宜的模糊），比逐帧现画省掉一大截时间。
    """
    pad = _WAIT_SHADOW_PAD
    size = QSize(
        max(1, round((width + 2 * pad) * ratio)),
        max(1, round((height + 2 * pad) * ratio)),
    )
    pixmap = QPixmap(size)
    pixmap.fill(Qt.transparent)
    # 带 dpr 的画布由 Qt 换算成逻辑坐标，这里不再自己缩放一次。
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.translate(float(pad), float(pad))
    card = QRectF(0.0, 0.0, float(width), float(height))
    painter.setBrush(Qt.NoBrush)
    for step in range(_SHADOW_LAYERS):
        width_px = 3.0 + step * 3.5
        painter.setPen(QPen(QColor(0, 0, 0, 30 - step * 6), width_px))
        painter.drawRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
    painter.end()
    return pixmap


@lru_cache(maxsize=16)
def _render_wait_sprite(index: int, width: int, height: int, ratio: float) -> QPixmap:
    """等待动画里第 ``index`` 张卡的整张图：投影、暗缝、卡面、压暗与亮边一次画好。

    这些层相对卡片都是静止的，动的只是整张卡。逐帧给 7 张卡各描两道抗锯齿圆角路径
    （临边暗缝与里圈亮边）是这条动画最大的一笔开销：高分屏上单帧就超过一帧预算，
    牌堆摊开时明显发卡。这里把它们与投影、卡面一起预渲染成一张位图，每帧只旋转着贴一次；
    第 0 张用正面卡面，其余都是牌背，并按 :data:`_WAIT_DIM` 逐张压暗。

    图比卡片四边各大 :data:`_WAIT_SPRITE_PAD`（下沿再多 :data:`_WAIT_SHADOW_DROP`）：
    投影与描边都伸出卡片轮廓之外，留白让它们整段落在这张图里。
    """
    pad = _WAIT_SPRITE_PAD
    drop = _WAIT_SHADOW_DROP
    size = QSize(
        max(1, round((width + 2 * pad) * ratio)),
        max(1, round((height + 2 * pad + drop) * ratio)),
    )
    pixmap = QPixmap(size)
    pixmap.fill(Qt.transparent)
    # 带 dpr 的画布由 Qt 换算成逻辑坐标，这里不再自己缩放一次。
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    # 卡片在这张图里的位置：左右与上方是 pad，下方是 pad + drop。
    card = QRectF(float(pad), float(pad), float(width), float(height))
    painter.drawPixmap(
        QPointF(0.0, float(drop)), _render_card_shadow(width, height, ratio)
    )
    silhouette = QPainterPath()
    silhouette.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
    # 贴边的一道暗缝：两张深色卡叠在一起时，这条缝把上面那张的轮廓压出来。
    painter.setPen(QPen(QColor(0, 0, 0, _WAIT_CREASE_ALPHA), _WAIT_CREASE_WIDTH))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(silhouette)
    painter.drawPixmap(
        QPointF(card.left(), card.top()),
        _render_card_face(width, height, ratio)
        if index == 0
        else _render_card_back(width, height, ratio),
    )
    # 越靠后的卡压得越暗：一叠牌因此有前亮后暗的层次。
    dim = _WAIT_DIM[min(index, len(_WAIT_DIM) - 1)]
    if dim:
        painter.fillPath(silhouette, QColor(0, 0, 0, dim))
    # 里圈一道亮边：沿轮廓往里收 1px 再描一条细线，卡片边缘因此有一条清晰的亮线，
    # 不会和下面那张卡的黑边糊成一片。
    inset = _WAIT_RIM_INSET
    rim_path = QPainterPath()
    rim_path.addRoundedRect(
        card.adjusted(inset, inset, -inset, -inset),
        max(1.0, CARD_RADIUS - inset),
        max(1.0, CARD_RADIUS - inset),
    )
    painter.setPen(
        QPen(QColor(255, 255, 255, round(255 * _WAIT_EDGE_ALPHA)), _WAIT_EDGE_WIDTH)
    )
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(rim_path)
    painter.end()
    return pixmap


@lru_cache(maxsize=4)
def _render_wait_sprites(
    width: int, height: int, ratio: float
) -> tuple[QPixmap, ...]:
    """一整叠牌的预渲染图（第 0 张在最上面）；尺寸与屏幕像素比不变就一直复用。"""
    return tuple(
        _render_wait_sprite(index, width, height, ratio)
        for index in range(WAIT_STACK_CARDS)
    )


# 跨模块消费者只导入这些公开名：与私有实现是同一对象，不是第二份实现。
CardPose = _CardPose
CYBER_PERIOD_MS = _CYBER_PERIOD_MS
SHADOW_LAYERS = _SHADOW_LAYERS
WAIT_SPRITE_PAD = _WAIT_SPRITE_PAD
paint_card_particles = _paint_card_particles
render_card_face = _render_card_face
render_title_halo = _render_title_halo
render_wait_sprites = _render_wait_sprites
