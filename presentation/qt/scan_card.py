"""“查找设备”的卡片按钮：按钮本体就是一张与仪器卡片同形同大的深色卡片，正中一行渐变标题。

卡面来自一段 HTML/CSS 的 Uiverse 卡片（原效果是 190×254 的竖卡），这里用 Qt 的技术栈复刻它的
**悬停动效**：

- 卡片背后只有一层投影（``box-shadow``）。原 CSS ``::after`` 的粉→青霓虹光斑**不要**：
  卡片外面不再有一圈柔光，悬停也不会让它变亮、加厚。
- 悬停时卡面上的两行字在 0.6s 里淡到看不见，缓动
  ``cubic-bezier(0.175, 0.885, 0.32, 1.275)``：冲过终点再弹回来。鼠标移开时同一条
  时间轴倒放回去（文字一起淡回来）。
- 原 CSS 在卡片底下还有一张紫→蓝渐变底卡（``::before``），这里**不要**：卡片外面只有
  投影，悬停也不会从卡片背后转出一张色卡来。
- 投影比卡片大一圈，伸出父控件上沿的那一段会被裁掉。结果区因此在卡片上方留了
  :data:`SCAN_CARD_HEADROOM` 的一圈空白（见 ``instrument_discovery_panel``），让投影落得下。

**按钮的形状大小就是卡片的形状大小**：控件固定为 :data:`CARD_WIDTH` × :data:`CARD_HEIGHT`、
圆角取 :data:`presentation.qt.theme.CARD_RADIUS`，这两份都不是本模块自己定的，而是与仪器
卡片（:mod:`presentation.qt.device_cards`）共用，因此“查找设备”按钮始终与结果区里的仪器
卡片同形同大；布局里的占位、可点区域与悬停触发
范围都只有那张卡片，四周没有一圈既是空地又吃悬停的留白。投影本来要画到卡片外面去，而 Qt
会把画到控件矩形外的像素裁掉：这层因此画在同级的一张透明覆盖层上
（:class:`_CardBackdrop`），它不进布局、不吃鼠标，只跟着卡片的位置走。

卡面本身一直停在“亮起”的状态：卡面提亮、青绿柔光、三团光晕、六个外飘的粒子、斜向高光、
四角角标都亮着；“查找设备”四个字以青绿→天蓝的渐变标题落在**卡片正中**，下面一行副标题
留在底边。卡面内部的环境动效照旧：四条横向光带（3s 一轮，各自错开）、自上而下扫过的扫描线
（2s 一轮）与粒子的外飘（2s 一轮）。

实现：**整块自绘**（``paintEvent`` 依次画卡面、光带/扫描线/粒子、标题与副标题、高光），
覆盖层自己画投影。不随时间变化的那些层（卡面、柔光、角标）预算成一张位图；悬停进度由
一条 ``QVariantAnimation`` 推进，环境动效由一个 30fps 的计时器推进。样式表表达不了伪元素、
``transition`` 与 ``transform``，因此本控件不着样式表：字号在本模块给出，深色卡面与
青绿/靛蓝/紫青配色在 :mod:`presentation.qt.photon_card`（尺寸取自仪器卡片）；这套配色是
这段效果的一部分，不并入浅色主题的令牌；焦点框仍取 :data:`theme.TOKENS` 的主色）。

它仍是 ``QPushButton`` 的子类：``clicked``、``setEnabled``、``setToolTip``、键盘
空格/回车与悬浮提示照旧，调用方不必知道它是自绘的。

同一个模块里还有扫描期间的等待动画（:class:`ScanWaitStack`）：点下去之后按钮收走，
同一位置换成 7 张与按钮同尺寸的卡叠成的一叠（7 张只是动画，与这次查到几台设备无关）。
整叠牌以中间那张为准对称摊成一把扇形，再像捻牌一样从一侧到另一侧轻轻拨一遍，最后叠回
原样；停顿一下再来一轮。摊开时最上面那张与压在它右边的几张同步转开，左半边的牌由内到外
一张接一张跟上，叠回时反过来：扇形每一刻的比例都与摊满时一致，下层卡不会因为转得慢而
抢在最上面那张前面露出来。最上面那张是“查找设备”的完整卡面，下面几张都是牌背（渐变 + 斜纹
+ 内框 + 小菱形）、越往后压得越暗；每张卡边缘还有一道贴边的暗缝和一圈亮边，因此叠在一起
时读得出“这是一叠牌”，不会糊成一团。原来的等待动画是几张卡各绕自己的中心转满一整圈，
同时有 3、4 张卡转到不同角度，光晕与角标搅在一起——那是“乱”的来源。控件本身不吃鼠标、
不占焦点，也不改变版面。每走完一整轮（牌堆复原）它发出一次
:attr:`ScanWaitStack.cycle_finished`：设备发现面板据此保证“查找设备”至少完整播放一轮
动画，才把结果换进结果区；结果还没回来就继续下一轮。

等待动画收拢之后，结果卡片不是瞬间出现：发牌与翻牌现在由独立的
:class:`presentation.qt.card_deal_animation.CardDealAnimation` 播放，它从按钮牌堆
原来的位置往结果位一张张发牌（背面朝上，背面取
:attr:`presentation.qt.card_assets.CardAsset.back`：与等待动画最上面那张牌同一张绿色光子
卡面，牌背朝上时还叠着同一套绿色粒子），全部落定后
停一下，再从左到右逐张翻开，把真正的仪器卡片露出来。落点就是卡片最终所在的位置：
扫到几台仪器就有几张卡片，发牌前结果区已经按这个数量排定版面，发牌与翻牌因此都落在
同一处。动画只认资产、落点与顺序，不持有卡片控件；面板把卡片先藏起来（仍占着版面），
动画翻到哪张就发一次 ``card_revealed``，面板据此恢复哪张。本模块因此只剩“查找设备”
按钮与扫描等待牌堆这两段画面；卡面、等待时间轴与牌堆预渲染都在
:mod:`presentation.qt.scan_card_scene`，两个入口读同一份。

**每帧只贴图，不重新描边**：投影、临边暗缝、卡面、压暗与亮边相对卡片都是静止的，只有整张
卡在动；每帧给 7 张卡各描两道抗锯齿圆角路径曾经是这条动画最大的一笔开销（高分屏上单帧
描边就超过一帧预算，动画因此发卡）。这些层现在按“第几张卡”预渲染成一整张图
（:func:`_render_wait_sprite`），每帧只把露得出来的那几张旋转着贴上去；完全叠在上一张下面、
一点也看不见的卡直接跳过。帧间隔因此从 30fps 提到约 60fps（:data:`WAIT_FRAME_MS`）。
"""
from __future__ import annotations

from PySide6.QtCore import (
    QEasingCurve,
    QElapsedTimer,
    QEvent,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QPushButton, QSizePolicy, QWidget

from .instrument_card_model import CARD_HEIGHT, CARD_WIDTH
from .photon_card import (
    BLACK as _BLACK,
    PARTICLE_PERIOD_MS as _PARTICLE_PERIOD_MS,
    alpha as _alpha,
)
from .scan_card_scene import (
    CARD_TEXT,
    CYBER_PERIOD_MS as _CYBER_PERIOD_MS,
    CardPose as _CardPose,
    SHADOW_LAYERS as _SHADOW_LAYERS,
    WAIT_CYCLE_MS,
    WAIT_FRAME_MS,
    WAIT_SPRITE_PAD as _WAIT_SPRITE_PAD,
    WAIT_STACK_CARDS,
    WAIT_STACK_HEIGHT,
    WAIT_STACK_WIDTH,
    paint_card_particles as _paint_card_particles,
    paint_scan_card,
    render_card_face as _render_card_face,
    render_title_halo as _render_title_halo,
    render_wait_sprites as _render_wait_sprites,
    wait_open_amounts_at,
    wait_poses_at,
)
from .theme import CARD_RADIUS

__all__ = [
    "ScanPromptCard",
    "ScanWaitStack",
    "CARD_HEIGHT",
    "CARD_WIDTH",
    "SCAN_CARD_HEADROOM",
    "BACKDROP_MARGIN_X",
    "BACKDROP_MARGIN_Y",
    "HOVER_DURATION",
    "HOVER_CURVE",
]

# ---- 尺寸（原效果的 px 值） --------------------------------------------------

#: 卡片本体尺寸取自仪器卡片（:mod:`presentation.qt.device_cards`），圆角与仪器卡片共用
#: 一个值（:data:`presentation.qt.theme.CARD_RADIUS`）：按钮的形状、大小始终与仪器卡片
#: 一致（右下角那张装饰层不算在内），改仪器卡片就等于改这张按钮。

#: 卡片上方要留的一圈空白（结果区的上沿会把画到外面的像素裁掉）。投影伸出卡片约 7px，
#: 必须整段落在这圈空白里；12px 让投影四边都落得下，结果区上沿不会把它裁成一条硬边。
SCAN_CARD_HEADROOM = 12
#: 卡片背后那张装饰层（:class:`_CardBackdrop`）比卡片四边各大多少：Qt 会把画到控件矩形外的
#: 像素裁掉，而投影必须画在卡片外面。投影最外一层描边伸出去约 7px，留 8px 就够。这层不是
#: 按钮的一部分：它不占版面、不吃鼠标，只跟着卡片的位置走。
BACKDROP_MARGIN_X = 8
BACKDROP_MARGIN_Y = 8

# ---- 悬停动效 ----------------------------------------------------------------

#: ``transition: all 0.6s cubic-bezier(0.175, 0.885, 0.32, 1.275)``。
#: 两个方向都是整整 0.6s（中途折返也重走满），缓动冲过终点再弹回来。
HOVER_DURATION = 600
HOVER_CURVE = (0.175, 0.885, 0.32, 1.275)

# ---- 时间轴 ------------------------------------------------------------------

#: 30fps：光带、扫描线与粒子一直在走（“查找设备”按钮的环境装饰）。
_FRAME_MS = 33
#: 不可点时整块淡下去：浅色页面上“灰掉”比另配一套深色配色更清楚。
_DISABLED_OPACITY = 0.55


def _hover_curve() -> QEasingCurve:
    """``cubic-bezier(0.175, 0.885, 0.32, 1.275)``：冲过终点再弹回来的一档缓动。"""
    x1, y1, x2, y2 = HOVER_CURVE
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(QPointF(x1, y1), QPointF(x2, y2), QPointF(1.0, 1.0))
    return curve


class _CardBackdrop(QWidget):
    """卡片背后那一层装饰：投影。

    按钮本体只有卡片那么大（:data:`CARD_WIDTH` × :data:`CARD_HEIGHT`），而投影本来就露在
    卡片外面，Qt 却会把画到控件矩形外的像素裁掉；于是把它放到这张**同级的透明覆盖层**上：
    它比卡片四边各大 :data:`BACKDROP_MARGIN_X` / :data:`BACKDROP_MARGIN_Y`，不进任何布局、
    不吃鼠标（``WA_TransparentForMouseEvents``），位置与可见性由卡片在
    :meth:`ScanPromptCard._sync_backdrop` 里钉住（并用 ``stackUnder`` 压在卡片下面），
    启用状态也从卡片上读。因此它只是卡片的一层画布：用户点不到它，悬停也不会因为落在它
    上面而触发，页面里其他控件的层级也不因它而变。

    坐标与卡片共用父控件的坐标系，卡片在这张覆盖层里的矩形由 :meth:`_card_rect` 现算。
    """

    def __init__(self, card: "ScanPromptCard", parent: QWidget) -> None:
        super().__init__(parent)
        self._card = card
        self.setObjectName("scanCardBackdrop")
        # 它只是画布：点击、悬停与键盘焦点一概不要，全都留给卡片本体。
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)

    # ---- 坐标 ---------------------------------------------------------------

    def _card_rect(self) -> QRectF:
        """卡片本体在这张覆盖层里的矩形（两者共用一个父控件，坐标只差一层留白）。"""
        card = self._card
        offset = card.pos() - self.pos()
        return QRectF(
            float(offset.x()),
            float(offset.y()),
            float(card.width()),
            float(card.height()),
        )

    # ---- 绘制 ---------------------------------------------------------------

    def paintEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """投影压在卡片底下，只有露在卡片外面的部分看得见。"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if not self._card.isEnabled():
            painter.setOpacity(_DISABLED_OPACITY)
        card = self._card_rect()
        if card.isEmpty():
            return
        silhouette = QPainterPath()
        silhouette.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
        self._paint_outer_shadow(painter, silhouette)

    def _paint_outer_shadow(self, painter: QPainter, silhouette: QPainterPath) -> None:
        """``box-shadow: 0 0 20px rgba(0, 0, 0, 0.3)``：几层由外向内收窄的深色描边。"""
        painter.setBrush(Qt.NoBrush)
        for step in range(_SHADOW_LAYERS):
            width = 2.0 + step * 3.0
            painter.setPen(QPen(_alpha(_BLACK, (26 - step * 5) / 255.0), width))
            painter.drawPath(silhouette)


class ScanPromptCard(QPushButton):
    """“查找设备”按钮：一张一直亮着的深色卡片，正中是渐变标题；悬停时文字淡出。

    卡片自上而下读：正中一行 28px 的青绿→天蓝渐变标题（带一层青绿光晕），底边一行小字
    副标题，四角是靛蓝角标。卡片内部一直有动效：四条横向光带缓慢长出又收回、一条扫描带
    自上而下扫过、六个小亮点向外飘散；卡面还压着一层柔光与一道斜向高光。

    **悬停动效**：卡面上的两行字在 0.6s 里淡到看不见，鼠标移开时同一条时间轴倒放回去。
    原 CSS 的 ``::after``（卡片背后的霓虹光斑）与 ``::before``（紫→蓝渐变底卡）都不保留：
    卡片外面只有一层投影，悬停也不会让它变亮或长出一圈色卡。

    **尺寸就是卡片本身**：控件固定为 :data:`CARD_WIDTH` × :data:`CARD_HEIGHT`，这两个值
    取自仪器卡片（:mod:`presentation.qt.device_cards`），由 :meth:`sizeHint` 交给布局，
    因此它在页面里的占位、可点区域与悬停触发范围都只有那张卡片，四周再没有一圈吃版面又
    吃悬停的空地；仪器卡片改多大，这个按钮就跟到多大。要露在卡片外面的那层投影画在同级
    的透明覆盖层上（:class:`_CardBackdrop`），它不进布局、不吃鼠标，只跟着卡片的位置走；
    动效因此也不会改变版面。
    """

    def __init__(self, text: str = CARD_TEXT, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("scanPromptCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._apply_fixed_size()

        #: 环境相位（光带与扫描线）与粒子相位，都在 0..1 之间循环。
        self._ambient = 0.0
        self._particle = 0.0
        #: 悬停进度：0 是静止，1 是完全悬停（缓动过的值，中途会略微冲过头）。
        self._hover = 0.0
        #: 焦点框只在键盘走到这里时画：鼠标点出来的焦点不该在卡片外留一圈线。
        self._focus_visible = False
        #: 卡面与投影是否可见：收牌动画期间先让位给牌堆，不改变版面与按钮几何。
        self._face_visible = True
        #: 不随时间变化的那些层（卡面、柔光、角标）的预渲染图。
        self._face = QPixmap()
        self._face_key: tuple[int, int, float] | None = None
        #: 标题光晕的预渲染图（按文字与屏幕像素比缓存）。
        self._halo = QPixmap()
        self._halo_key: tuple[str, float] | None = None
        #: 卡片背后那层装饰（投影）：有父控件时才有，跟着卡片的位置走。
        self._backdrop: _CardBackdrop | None = None
        self._clock = QElapsedTimer()
        self._clock.start()
        self._last_tick = 0

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(_FRAME_MS)
        self._frame_timer.timeout.connect(self._advance)

        #: 悬停那 0.6s 的缓动：两个方向都走满 ``HOVER_DURATION``（与 CSS 一致）。
        self._hover_animation = QVariantAnimation(self)
        self._hover_animation.setDuration(HOVER_DURATION)
        self._hover_animation.setEasingCurve(_hover_curve())
        self._hover_animation.valueChanged.connect(self._set_hover)

    # ---- 尺寸 ---------------------------------------------------------------

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        """按钮的大小就是仪器卡片的大小：布局里占的就是那张卡片的尺寸。"""
        return QSize(int(CARD_WIDTH), int(CARD_HEIGHT))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return self.sizeHint()

    def _apply_fixed_size(self) -> None:
        """把卡片的尺寸钉死在设计尺寸上。

        样式表里的 ``QPushButton`` 规则（内边距与 ``min-height``）会给每个按钮补一条最小
        高度：卡片按钮落在别的控件（结果框里的按钮行、提示行）旁边时会被压扁成一行高。
        样式每次重新落一遍都会改回来，因此在 :meth:`changeEvent` 里再钉一次。
        """
        self.setFixedSize(self.sizeHint())

    def changeEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        if event.type() == QEvent.Type.StyleChange:
            self._apply_fixed_size()
            self._sync_backdrop()
        elif event.type() == QEvent.Type.EnabledChange:
            # 灰掉的卡片不该还停在悬停那一格：Qt 不给被禁用的控件送鼠标进出事件，
            # 鼠标正好停在上面时禁用它就收不到 ``leaveEvent``，这里替它回到静止。
            if not self.isEnabled():
                self._hover_animation.stop()
                self._hover = 0.0
            # 整块的明暗换了：背后那层装饰跟着一起淡。
            self._refresh_backdrop()
            self.update()
        super().changeEvent(event)

    def _card_rect(self) -> QRectF:
        """卡片本体在控件里的矩形：按钮就是卡片，所以是整块控件矩形。"""
        return QRectF(self.rect())

    def set_face_visible(self, visible: bool) -> None:
        """显示/隐藏整张卡面与背后的投影，不改变版面或按钮几何。

        收牌动画期间由设备发现面板调用：此刻“查找设备”卡片的位置是收牌终点，卡面
        先让位给覆盖层上的牌堆，动画播完再和页头文字一起露出来。
        """
        visible = bool(visible)
        if visible == self._face_visible:
            return
        self._face_visible = visible
        self._sync_backdrop()
        self.update()

    def face_visible(self) -> bool:
        """卡面当前是否可见（收牌动画期间为 ``False``）。"""
        return self._face_visible

    # ---- 卡片背后的装饰层 ---------------------------------------------------

    def _sync_backdrop(self) -> None:
        """让背后那层装饰跟着卡片：换父控件时重建，随后把位置、大小与可见性钉住。

        装饰层与卡片同级（在同一个父控件里），所以两者的坐标系只差一层留白；卡片在布局里
        挪动或父控件重排（:meth:`moveEvent` / :meth:`resizeEvent`）时都要再对一次。
        """
        parent = self.parentWidget()
        if parent is None:
            self._drop_backdrop()
            return
        backdrop = self._backdrop
        if backdrop is None or backdrop.parentWidget() is not parent:
            self._drop_backdrop()
            backdrop = _CardBackdrop(self, parent)
            self._backdrop = backdrop
        backdrop.setGeometry(
            self.geometry().adjusted(
                -BACKDROP_MARGIN_X, -BACKDROP_MARGIN_Y, BACKDROP_MARGIN_X, BACKDROP_MARGIN_Y
            )
        )
        backdrop.setVisible(self.isVisible() and self._face_visible)
        # 装饰层压在卡片底下：两个同级控件谁在上面，靠这一句定下来。这里只把装饰层按下去，
        # 卡片自己不越到任何同级控件上面（``raise_()`` 会把卡片顶到后来出现的同级控件
        # 之上，装饰层的位置本来不该改变页面的层级）。
        backdrop.stackUnder(self)

    def _drop_backdrop(self) -> None:
        """扔掉背后那层装饰（换父控件、控件还没进界面时）。"""
        backdrop = self._backdrop
        if backdrop is None:
            return
        self._backdrop = None
        backdrop.hide()
        backdrop.deleteLater()

    def _refresh_backdrop(self) -> None:
        """装饰层重画：整块的明暗（启用状态）变了。"""
        backdrop = self._backdrop
        if backdrop is None:
            return
        backdrop.update()

    def moveEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        self._sync_backdrop()
        super().moveEvent(event)

    def resizeEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        self._sync_backdrop()
        super().resizeEvent(event)

    def event(self, event):  # noqa: N802 - Qt 覆盖方法
        if event.type() == QEvent.Type.ParentChange:
            # 换了父控件：装饰层要跟着搬过去（真正的几何在下一轮 move/resize 里对）。
            self._sync_backdrop()
        return super().event(event)

    @property
    def hover_progress(self) -> float:
        """悬停进度（0 静止、1 完全悬停）：卡面上的两行字按它算淡出。"""
        return self._hover

    # ---- 动画 ---------------------------------------------------------------

    def _advance(self) -> None:
        """推进光带、扫描线与粒子（悬停那 0.6s 由另一条动画自己走）。"""
        now = self._clock.elapsed()
        delta = max(0, min(now - self._last_tick, 100))
        self._last_tick = now
        self._ambient = (self._ambient + delta / _CYBER_PERIOD_MS) % 1.0
        self._particle = (self._particle + delta / _PARTICLE_PERIOD_MS) % 1.0
        self.update()

    def _set_hover(self, value: float) -> None:
        """悬停进度（0..1，缓动过的值）变了：卡面上的两行字按它算淡出，重画卡片。"""
        self._hover = float(value)
        self.update()

    def _animate_hover(self, target: float) -> None:
        """让悬停进度走到 ``target``：整个过渡 0.6s，中途折返也重走满 0.6s（与 CSS 一致）。"""
        animation = self._hover_animation
        animation.stop()
        if abs(target - self._hover) < 1e-3:
            self._set_hover(target)
            return
        animation.setStartValue(self._hover)
        animation.setEndValue(target)
        animation.start()

    def enterEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """鼠标进来：卡面上的两行字开始淡出。"""
        self._animate_hover(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """鼠标移开：同一条时间轴倒放回去，文字一起淡回来。"""
        self._animate_hover(0.0)
        super().leaveEvent(event)

    def showEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        # 样式表给 QPushButton 补的 min-height 会在显示时重新落一遍，尺寸要再钉一次。
        self._apply_fixed_size()
        self._last_tick = self._clock.elapsed()
        self._frame_timer.start()
        self._sync_backdrop()
        super().showEvent(event)

    def hideEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """收起时停下计时器：看不见的卡片不必重绘；悬停动效也直接落到终点。"""
        self._frame_timer.stop()
        self._hover_animation.stop()
        self._hover = 0.0
        # 背后那层装饰跟着收起来。
        self._sync_backdrop()
        self._refresh_backdrop()
        super().hideEvent(event)

    def focusInEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """只有 Tab/键盘走过来的焦点才画焦点框（与网页的 ``:focus-visible`` 同理）。"""
        self._focus_visible = event.reason() not in (
            Qt.FocusReason.MouseFocusReason,
            Qt.FocusReason.ActiveWindowFocusReason,
            Qt.FocusReason.PopupFocusReason,
            Qt.FocusReason.OtherFocusReason,
        )
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        self._focus_visible = False
        self.update()
        super().focusOutEvent(event)

    # ---- 绘制 ---------------------------------------------------------------

    def paintEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """整张卡面交给 :func:`paint_scan_card`：与 QML 的 ``ScanCardPainted`` 同一份画法。

        投影要露在卡片外面，画在同级的装饰层上（:class:`_CardBackdrop`），不在这里：
        按钮本体只有卡片那么大。
        """
        if not self._face_visible:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if not self.isEnabled():
            painter.setOpacity(_DISABLED_OPACITY)
        card = self._card_rect()
        if card.isEmpty():
            return
        paint_scan_card(
            painter,
            card,
            face=self._card_face(),
            halo=self._title_halo(),
            ambient=self._ambient,
            particle=self._particle,
            hover=self._text_fade(),
            text=self.text() or CARD_TEXT,
            focus_visible=self._focus_visible,
        )

    def _card_face(self) -> QPixmap:
        """卡面那一叠的预渲染图：只在尺寸或屏幕像素比变化时重建。"""
        ratio = float(self.devicePixelRatioF())
        key = (self.width(), self.height(), round(ratio, 3))
        if self._face_key != key:
            self._face = self._render_face(ratio)
            self._face_key = key
        return self._face

    def _render_face(self, ratio: float) -> QPixmap:
        """渐变卡面、提亮、柔光与四角角标：都不动，整张预渲染（投影在装饰层上）。"""
        return _render_card_face(self.width(), self.height(), ratio)

    def _text_fade(self) -> float:
        """悬停时两行字淡到看不见的程度：0 是完全不透明，1 是完全看不见。

        悬停那 0.6s 的缓动会冲过终点（``cubic-bezier(…, 1.275)``），因此进度先夹到 0..1
        再算淡出，字不会反着亮回来。
        """
        return max(0.0, min(1.0, self._hover))

    def _title_halo(self) -> QPixmap:
        """标题光晕的预渲染图：按文字与屏幕像素比缓存，尺寸变化时才重建。"""
        ratio = float(self.devicePixelRatioF())
        key = (self.text() or CARD_TEXT, round(ratio, 3))
        if self._halo_key != key:
            self._halo = _render_title_halo(key[0], key[1])
            self._halo_key = key
        return self._halo


class ScanWaitStack(QWidget):
    """扫描进行中的等待动画：一叠 7 张卡摊成扇形、轻轻捻过一遍，再叠回原样。

    点“查找设备”之后，面板把按钮换成这个控件：7 张与按钮同尺寸的卡叠在一起（7 张只是
    动画，与这次真正查到几台设备无关）。整叠牌以中间那张为准对称摊成一把扇形
    （:data:`WAIT_FAN_STEP_DEG` / :data:`WAIT_FAN_PIVOT`），停一下，再从一侧到另一侧
    “捻”一遍（每张按顺序抬起来一点再落回去），最后叠回原样，停 :data:`WAIT_PAUSE_MS`
    再来一轮（:data:`WAIT_CYCLE_MS` 是这一整轮的时长）。摊开时最上面那张与压在它右边的
    几张同步转开，左半边的牌由内到外一张接一张跟上（叠回时反过来）：扇形每一刻的比例
    都与摊满时一致，下层卡不会因为转得慢而抢在最上面那张前面露出边角。

    动作是这样收敛的：同一时刻只有一两张卡在动；最上面那张是“查找设备”的卡面，下面
    几张都是牌背（:func:`_render_card_back`：渐变 + 斜纹 + 内框 + 小菱形），越靠后压得
    越暗（:data:`_WAIT_DIM`）；每张卡还带一道贴边的暗缝与一圈亮边
    （:data:`_WAIT_CREASE_ALPHA` / :data:`_WAIT_EDGE_ALPHA`），卡与卡之间因此有明确的
    轮廓，叠在一起时读得出“这是一叠牌”，不会糊成一片。原来的等待动画是几张卡各绕自己
    的中心转满一整圈，同时有 3、4 张卡转到不同角度，光晕与角标搅在一起——那是“乱”的
    来源。

    它只是动画：不吃鼠标（``WA_TransparentForMouseEvents``）、不占键盘焦点，也不改变
    版面。控件固定为 :data:`WAIT_STACK_WIDTH` × :data:`WAIT_STACK_HEIGHT` 的舞台（比
    卡片宽），扇形最外那张卡也落在自己的矩形里，不会被结果区上沿裁成一条硬边。卡面与
    按钮是同一张预渲染图（:func:`_render_card_face`）；整个“一张牌”的投影、暗缝、卡面、
    压暗与亮边则一起烘焙进 :func:`_render_wait_sprite` 的一张图里，每帧只旋转着贴一次
    （逐帧重描两道抗锯齿圆角路径在高分屏上会直接吃掉一帧预算），帧间隔约 60fps
    （:data:`WAIT_FRAME_MS`）；粒子只画在最上面那张卡上，不会让一叠卡各飘一团。

    每走完一整轮（7 张全部叠回原样）发出一次 :attr:`cycle_finished`：设备发现面板等到
    这一刻才把扫描结果换进结果区，因此一次查找至少完整播完一轮动画；结果还没回来就继续
    下一轮。牌的摊开与叠回中途从不被打断。
    """

    #: 一整轮动画走完（牌堆复原）时发出；面板据此决定什么时候进入下一步。
    cycle_finished = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("scanWaitStack")
        # 这是动画，不是按钮：点击、悬停与键盘焦点都留在面板上。
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setFixedSize(self.sizeHint())

        #: 本轮动画已经走到哪一刻（0..WAIT_CYCLE_MS），每帧按它算每张卡的位置。
        self._elapsed = 0.0
        #: 从显示到现在已经走完的整轮数：跨过一轮就发一次 ``cycle_finished``。
        self._completed_cycles = 0
        #: 粒子相位（0..1，2s 一轮）：与“查找设备”按钮同一条时间轴，只画在最上面那张卡上。
        self._particle = 0.0
        #: 整叠牌的预渲染图（第 0 张在最上面）：每帧只旋转着贴，不重描边。
        self._sprites: tuple[QPixmap, ...] = ()
        self._sprites_key: tuple[int, int, float] | None = None
        self._clock = QElapsedTimer()
        self._clock.start()

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(WAIT_FRAME_MS)
        self._frame_timer.timeout.connect(self._advance)

    # ---- 尺寸 ---------------------------------------------------------------

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        """舞台正好装得下摊开的扇形：比卡片宽，卡片本身在舞台正中。"""
        return QSize(WAIT_STACK_WIDTH, WAIT_STACK_HEIGHT)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return self.sizeHint()

    # ---- 时间轴 -------------------------------------------------------------

    def open_amounts_at(self, elapsed_ms: float) -> tuple[float, ...]:
        """这一刻每张卡各自摊开了多少（同 :func:`wait_open_amounts_at`）。"""
        return wait_open_amounts_at(elapsed_ms)

    def poses_at(self, elapsed_ms: float) -> tuple[_CardPose, ...]:
        """这一刻每张卡的位置与角度（同 :func:`wait_poses_at`）。"""
        return wait_poses_at(elapsed_ms)

    @property
    def current_poses(self) -> tuple[_CardPose, ...]:
        """当前画在屏幕上的每张卡的位置与角度（第 0 项是最上面那张）。"""
        return self.poses_at(self._elapsed)

    def _advance(self) -> None:
        """推进到这一刻并重画；跨过一整轮就通知面板“牌堆复原了”。

        计时从显示那一刻开始累加，因此跨过的轮数按 ``WAIT_CYCLE_MS`` 整除算；停顿期间
        也在计时，跨过整轮边界时所有卡刚刚叠回原样（新的一轮从这一刻起步）。
        """
        total = self._clock.elapsed()
        self._elapsed = float(total % WAIT_CYCLE_MS)
        self._particle = (total / _PARTICLE_PERIOD_MS) % 1.0
        self.update()
        completed = int(total // WAIT_CYCLE_MS)
        if completed > self._completed_cycles:
            self._completed_cycles = completed
            self.cycle_finished.emit()

    def finish_cycle(self) -> None:
        """立刻把当前这一轮走完：牌堆复原，并发出 :attr:`cycle_finished`。

        动画本身按时间走；只有已经拿到结果、却还在等这一轮走完的调用方（测试）需要这
        个确定性的收尾：所有卡都叠回原样，计时从头开始。
        """
        self._elapsed = 0.0
        self._particle = 0.0
        self._completed_cycles = 0
        self._clock.start()
        self.update()
        self.cycle_finished.emit()

    def showEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        # 每次出现都从“一整叠”开始，再摊开。
        self._elapsed = 0.0
        self._particle = 0.0
        self._completed_cycles = 0
        self._clock.start()
        self._frame_timer.start()
        super().showEvent(event)

    def hideEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """收起来就停下计时器，并把位置归零：下一次查找重新从一整叠开始。"""
        self._frame_timer.stop()
        self._elapsed = 0.0
        self._particle = 0.0
        self._completed_cycles = 0
        super().hideEvent(event)

    # ---- 绘制 ---------------------------------------------------------------

    def paintEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """每帧只把预渲染好的整张卡旋转着贴上去；最上面那张最后落笔。

        卡上的投影、暗缝、压暗与亮边都不随动画变化，已经烘焙进
        :func:`_render_wait_sprite` 的一张图里；这里不再逐帧描圆角路径（那是原来单帧
        的主要开销）。完全叠在上方那张下面、一点也看不见的卡直接跳过，粒子只画在
        最上面那张卡上。
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        sprites = self._deck_sprites()
        centre = QPointF(self.width() / 2.0, self.height() / 2.0)
        half_width = float(CARD_WIDTH) / 2.0
        half_height = float(CARD_HEIGHT) / 2.0
        pad = float(_WAIT_SPRITE_PAD)
        poses = self.poses_at(self._elapsed)
        # 卡片按 0（最上面）到 6（最底下）叠放：第 i 张与第 i-1 张姿态完全相同时，
        # 它被上一张严丝合缝地盖住，画了也看不见。反过来从底下往上画，只画看得见的。
        visible = [
            index
            for index in range(WAIT_STACK_CARDS)
            if index == 0 or poses[index] != poses[index - 1]
        ]
        for index in reversed(visible):
            pose = poses[index]
            painter.save()
            painter.translate(centre + QPointF(pose.x, pose.y))
            painter.rotate(pose.angle)
            painter.drawPixmap(
                QPointF(-half_width - pad, -half_height - pad), sprites[index]
            )
            painter.restore()
        # 粒子只属于最上面那张卡：一叠卡各飘一团就又把画面弄花了。
        top = poses[0]
        painter.save()
        painter.translate(centre + QPointF(top.x, top.y))
        painter.rotate(top.angle)
        card = QRectF(-half_width, -half_height, float(CARD_WIDTH), float(CARD_HEIGHT))
        silhouette = QPainterPath()
        silhouette.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
        painter.setClipPath(silhouette)
        _paint_card_particles(painter, card, self._particle)
        painter.restore()

    def _deck_sprites(self) -> tuple[QPixmap, ...]:
        """这一叠的预渲染图：尺寸或屏幕像素比变化时才重建。"""
        ratio = float(self.devicePixelRatioF())
        key = (int(CARD_WIDTH), int(CARD_HEIGHT), round(ratio, 3))
        if self._sprites_key != key:
            self._sprites = _render_wait_sprites(*key)
            self._sprites_key = key
        return self._sprites
