"""把仪器卡片正面、卡片投影、“查找设备”卡面与等待牌堆注册给 QML 的绘制项。

QML 是声明式语言，不能直接调用 Widgets 的 ``paintEvent``；要让两个入口看到同一份画面，
就把整块绘制做成 ``QQuickPaintedItem``，它内部调用 Widgets 已在用的绘制函数：

- :class:`CardFrontPainted` 调用 :func:`presentation.qt.card_assets.render_card_front`，
  卡片内容来自同一份 :class:`~presentation.qt.device_cards.InstrumentCardData`，行位置
  由 :func:`~presentation.qt.device_cards.card_row_plan` 算定，仪器图按主体包围盒等比
  放入图片区、未选中时去色变淡——因此与真实卡片的版面逐项同源；
- :class:`CardShadowPainted` 画卡片外面那一圈投影（卡片本体压在它上面）；
- :class:`ScanCardPainted` 调用 :func:`presentation.qt.scan_card.paint_scan_card`，与
  Widgets 的 ``ScanPromptCard`` 共用同一份卡面 / 光带 / 扫描线 / 粒子 / 两行字 / 高光；
- :class:`WaitDeckPainted` 调用 ``scan_card`` 的整叠牌预渲染图与
  :func:`presentation.qt.scan_card.wait_poses_at`，摊开、停顿、捻牌、叠回的角度与位置
  与 Widgets 的 ``ScanWaitStack`` 由同一条纯函数决定。

**渲染必须在绘制之外完成，绘制路径也不读窗口。** 在 ``paint()`` 里调 ``self.window()``
会让 Qt 在场景项被删掉（例如清空结果时卡片随模型一道销毁）时重入窗口析构，把整个
``QQuickWindow`` 一起销毁；在 ``paint()`` 里建 ``QPixmap`` 也会让每帧都重新解码仪器图。
因此耗时的那一步（解码仪器图、建卡面位图、算文字路径）放在 ``_render()`` 里，由
``componentComplete``、属性变化与尺寸变化触发；``paint()`` 只贴已经准备好的位图。

屏幕像素比只在窗口变化时问一次屏幕（``QGuiApplication.primaryScreen()``），不在绘制
期间访问窗口。

Qt 对同一 ``(模块, 版本, 名称)`` 的重复注册会返回失败码，因此这里用模块级标记记住
“已经注册过”，重复调用直接返回。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Property, QPointF, QRectF, QSize, Qt, QUrl
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtQml import qmlRegisterType
from PySide6.QtQuick import QQuickPaintedItem

from ..card_assets import render_card_front
from ..device_cards import CARD_HEIGHT, CARD_WIDTH, InstrumentCardData
from ..scan_card import (
    CARD_TEXT,
    WAIT_CYCLE_MS,
    WAIT_STACK_CARDS,
    WAIT_STACK_HEIGHT,
    WAIT_STACK_WIDTH,
    _PARTICLE_PERIOD_MS,
    _SHADOW_LAYERS,
    _WAIT_SPRITE_PAD,
    _paint_card_particles,
    _render_card_face,
    _render_title_halo,
    _render_wait_sprites,
    paint_scan_card,
    wait_poses_at,
)
from ..theme import CARD_RADIUS, TOKENS

#: 投影绘制项比卡片四边各宽多少：投影要露在卡片外面，卡片本体压在它上面。
CARD_SHADOW_MARGIN = 8.0

__all__ = [
    "CARD_URI",
    "CARD_SHADOW_MARGIN",
    "CardFrontPainted",
    "CardShadowPainted",
    "ScanCardPainted",
    "WaitDeckPainted",
    "register_card_types",
]

#: QML 模块名与版本：组件里写 ``import ParityCard 1.0``。
CARD_URI = "ParityCard"
_card_registered = False


def _screen_ratio() -> float:
    """当前屏幕的像素比：只问屏幕，不问绘制项所在的窗口（见模块说明）。"""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return 1.0
    return float(screen.devicePixelRatio()) or 1.0


class CardFrontPainted(QQuickPaintedItem):
    """一张仪器卡片的正面：内容与 Widgets 的 ``InstrumentCard`` 读同一份数据。

    属性就是卡片上的全部事实（设备码、型号、角色、地址、状态说明、图片、是否选中、
    能否选中）与悬停状态；修改任何一项都会按当前尺寸重画一次位图。位图按控件当前尺寸
    与屏幕像素比渲染，因此高 DPI 只增加清晰度，不改变版面。
    """

    def __init__(self, parent=None) -> None:  # noqa: ANN001 - QML 构造
        super().__init__(parent)
        self._code = ""
        self._model = ""
        self._role = ""
        self._address = ""
        self._status = ""
        self._picture = QUrl()
        self._selected = False
        self._selectable = False
        self._hovered = False
        self._data: InstrumentCardData | None = None
        self._data_key: tuple | None = None
        self._front: QPixmap | None = None
        self._front_key: tuple | None = None
        self._ratio = 1.0
        self.setAntialiasing(True)
        self.setOpaquePainting(False)
        #: 尺寸与窗口变化都要按新的逻辑尺寸 / 像素比重建位图；这些信号都在绘制之外。
        self.widthChanged.connect(self._render)
        self.heightChanged.connect(self._render)
        self.windowChanged.connect(self._on_window_changed)

    # ---- 卡片内容 ---------------------------------------------------------

    def _changed(self) -> None:
        self._data_key = None
        self._render()

    @Property(str, notify=None)
    def code(self) -> str:
        return self._code

    @code.setter
    def code(self, value: str) -> None:
        value = str(value)
        if value != self._code:
            self._code = value
            self._changed()

    @Property(str, notify=None)
    def model(self) -> str:
        return self._model

    @model.setter
    def model(self, value: str) -> None:
        value = str(value)
        if value != self._model:
            self._model = value
            self._changed()

    @Property(str, notify=None)
    def role(self) -> str:
        return self._role

    @role.setter
    def role(self, value: str) -> None:
        value = str(value)
        if value != self._role:
            self._role = value
            self._changed()

    @Property(str, notify=None)
    def address(self) -> str:
        return self._address

    @address.setter
    def address(self, value: str) -> None:
        value = str(value)
        if value != self._address:
            self._address = value
            self._changed()

    @Property(str, notify=None)
    def status(self) -> str:
        return self._status

    @status.setter
    def status(self, value: str) -> None:
        value = str(value)
        if value != self._status:
            self._status = value
            self._changed()

    @Property("QUrl", notify=None)
    def picture(self) -> QUrl:
        return self._picture

    @picture.setter
    def picture(self, value) -> None:
        value = QUrl(value) if not isinstance(value, QUrl) else value
        if value != self._picture:
            self._picture = value
            self._changed()

    @Property(bool, notify=None)
    def selected(self) -> bool:
        return self._selected

    @selected.setter
    def selected(self, value: bool) -> None:
        value = bool(value)
        if value != self._selected:
            self._selected = value
            self._changed()

    @Property(bool, notify=None)
    def selectable(self) -> bool:
        return self._selectable

    @selectable.setter
    def selectable(self, value: bool) -> None:
        value = bool(value)
        if value != self._selectable:
            self._selectable = value
            self._changed()

    @Property(bool, notify=None)
    def hovered(self) -> bool:
        return self._hovered

    @hovered.setter
    def hovered(self, value: bool) -> None:
        value = bool(value)
        if value != self._hovered:
            self._hovered = value
            self.update()

    # ---- 渲染与绘制 -------------------------------------------------------

    def _picture_path(self) -> Path | None:
        local = self._picture.toLocalFile()
        return Path(local) if local else None

    def data(self) -> InstrumentCardData:
        """这一张卡片此刻要显示的数据（与真实卡片读同一份 ``InstrumentCardData``）。"""
        picture = self._picture_path()
        key = (
            self._code, self._model, self._role, self._address, self._status,
            str(picture), self._selected, self._selectable,
        )
        if self._data_key != key or self._data is None:
            self._data = InstrumentCardData(
                heading=self._code,
                code=self._code,
                model=self._model,
                role=self._role,
                address=self._address,
                status=self._status,
                checked=self._selected,
                checkable=self._selectable,
                picture_path=picture,
            )
            self._data_key = key
        return self._data

    def _on_window_changed(self) -> None:
        """换了窗口（或屏幕）：记下新的像素比并按新比例重建位图。"""
        ratio = _screen_ratio()
        if ratio != self._ratio:
            self._ratio = ratio
            self._render()

    def componentComplete(self) -> None:  # noqa: N802 - Qt 覆盖方法
        super().componentComplete()
        self._render()

    def _render(self) -> None:
        """按当前尺寸与像素比渲染卡片正面；内容与尺寸都没变时直接返回。"""
        if self.width() <= 0 or self.height() <= 0:
            return
        self.data()
        width = max(1, int(round(self.width())))
        height = max(1, int(round(self.height())))
        key = (self._data_key, width, height, round(self._ratio, 3))
        if key == self._front_key and self._front is not None:
            return
        self._front = render_card_front(
            self.data(),
            width=width,
            height=height,
            device_pixel_ratio=self._ratio,
        )
        self._front_key = key
        self.update()

    def front(self) -> QPixmap | None:
        """已经渲染好的卡片正面；还没渲染时返回 ``None``（下一次事件循环会补上）。"""
        return self._front

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return QSize(CARD_WIDTH, CARD_HEIGHT)

    def paint(self, painter: QPainter) -> None:
        """贴卡片正面位图，悬停时再补 1px 描边；这里不建位图、不碰窗口。"""
        if self.width() <= 0 or self.height() <= 0 or self._front is None:
            return
        painter.drawPixmap(0, 0, self._front)
        if not (self._hovered and not self._selected):
            return
        inset = 0.5
        radius = max(1.0, CARD_RADIUS - inset)
        path = QPainterPath()
        path.addRoundedRect(
            QRectF(self.contentsBoundingRect()).adjusted(inset, inset, -inset, -inset),
            radius,
            radius,
        )
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(TOKENS["border_strong"]), 1.0))
        painter.drawPath(path)


class CardShadowPainted(QQuickPaintedItem):
    """卡片背后那层装饰：投影。

    Qt 会把画到控件矩形外的像素裁掉，而投影本来就要露在卡片外面；Widgets 的做法是把
    投影画在一张与卡片**同级**的透明覆盖层上（``scan_card._CardBackdrop``）。QML 里同理：
    用一块比卡片四边各宽 :data:`CARD_SHADOW_MARGIN` 的绘制项画投影，卡片本体压在它上面。

    覆盖层的矩形并不总是对称的：Widgets 的覆盖层下沿正好落在父控件的下边，而那里就是
    卡片的下沿，因此投影只在左右与上方露出来。四个 ``inset*`` 告诉绘制项卡片在它里面的
    位置，画出来的轮廓才与卡片本体严丝合缝。
    """

    def __init__(self, parent=None) -> None:  # noqa: ANN001 - QML 构造
        super().__init__(parent)
        self._radius = float(CARD_RADIUS)
        self._insets = [CARD_SHADOW_MARGIN] * 4
        self.setAntialiasing(True)
        self.setOpaquePainting(False)

    @Property(float, notify=None)
    def radius(self) -> float:
        return self._radius

    @radius.setter
    def radius(self, value: float) -> None:
        value = max(0.0, float(value))
        if value != self._radius:
            self._radius = value
            self.update()

    def _set_inset(self, index: int, value: float) -> None:
        value = max(0.0, float(value))
        if value != self._insets[index]:
            self._insets[index] = value
            self.update()

    @Property(float, notify=None)
    def insetLeft(self) -> float:
        return self._insets[0]

    @insetLeft.setter
    def insetLeft(self, value: float) -> None:
        self._set_inset(0, value)

    @Property(float, notify=None)
    def insetTop(self) -> float:
        return self._insets[1]

    @insetTop.setter
    def insetTop(self, value: float) -> None:
        self._set_inset(1, value)

    @Property(float, notify=None)
    def insetRight(self) -> float:
        return self._insets[2]

    @insetRight.setter
    def insetRight(self, value: float) -> None:
        self._set_inset(2, value)

    @Property(float, notify=None)
    def insetBottom(self) -> float:
        return self._insets[3]

    @insetBottom.setter
    def insetBottom(self, value: float) -> None:
        self._set_inset(3, value)

    def paint(self, painter: QPainter) -> None:
        left, top, right, bottom = self._insets
        card = QRectF(self.contentsBoundingRect()).adjusted(
            left, top, -right, -bottom
        )
        if card.isEmpty():
            return
        silhouette = QPainterPath()
        silhouette.addRoundedRect(card, self._radius, self._radius)
        painter.save()
        painter.setBrush(Qt.NoBrush)
        for step in range(_SHADOW_LAYERS):
            width = 2.0 + step * 3.0
            painter.setPen(QPen(QColor(0, 0, 0, 26 - step * 5), width))
            painter.drawPath(silhouette)
        painter.restore()


class ScanCardPainted(QQuickPaintedItem):
    """“查找设备”的卡面：与 Widgets 的 ``ScanPromptCard`` 读同一份画法。

    ``ambient``（0..1，3s 一轮）同时推进四条横向光带与那条自上而下的扫描线，
    ``particlePhase``（0..1，2s 一轮）是六个亮点外飘的相位，``hover``（0..1）只让
    两行字淡出。QML 负责时长与缓动，这里只负责画。

    卡面与标题光晕两张预渲染位图放在 :meth:`_render` 里生成（绘制之外），因此每帧只
    贴图与画动效层。
    """

    def __init__(self, parent=None) -> None:  # noqa: ANN001 - QML 构造
        super().__init__(parent)
        self._hover = 0.0
        self._ambient = 0.0
        self._particle = 0.0
        self._face: QPixmap | None = None
        self._halo: QPixmap | None = None
        self._render_key: tuple | None = None
        self._ratio = 1.0
        self.setAntialiasing(True)
        self.setOpaquePainting(False)
        self.widthChanged.connect(self._render)
        self.heightChanged.connect(self._render)
        self.windowChanged.connect(self._on_window_changed)

    @Property(float, notify=None)
    def hover(self) -> float:
        return self._hover

    @hover.setter
    def hover(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if value != self._hover:
            self._hover = value
            self.update()

    @Property(float, notify=None)
    def ambient(self) -> float:
        return self._ambient

    @ambient.setter
    def ambient(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if value != self._ambient:
            self._ambient = value
            self.update()

    @Property(float, notify=None)
    def particlePhase(self) -> float:
        return self._particle

    @particlePhase.setter
    def particlePhase(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if value != self._particle:
            self._particle = value
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return QSize(CARD_WIDTH, CARD_HEIGHT)

    def _on_window_changed(self) -> None:
        ratio = _screen_ratio()
        if ratio != self._ratio:
            self._ratio = ratio
            self._render()

    def componentComplete(self) -> None:  # noqa: N802 - Qt 覆盖方法
        super().componentComplete()
        self._render()

    def _render(self) -> None:
        """生成卡面与标题光晕两张位图；尺寸与像素比不变时直接返回。"""
        width = max(1, int(round(self.width())))
        height = max(1, int(round(self.height())))
        key = (width, height, round(self._ratio, 3))
        if key == self._render_key and self._face is not None and self._halo is not None:
            return
        self._face = _render_card_face(width, height, self._ratio)
        self._halo = _render_title_halo(CARD_TEXT, self._ratio)
        self._render_key = key
        self.update()

    def face(self) -> QPixmap | None:
        """已经渲染好的卡面；还没渲染时返回 ``None``。"""
        return self._face

    def paint(self, painter: QPainter) -> None:
        rect = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        if rect.isEmpty() or self._face is None or self._halo is None:
            return
        paint_scan_card(
            painter,
            rect,
            face=self._face,
            halo=self._halo,
            ambient=self._ambient,
            particle=self._particle,
            hover=self._hover,
            text=CARD_TEXT,
        )


class WaitDeckPainted(QQuickPaintedItem):
    """扫描期间的等待牌堆：7 张卡摊成扇形、捻过一遍再叠回。

    ``elapsedMs`` 是这一轮动画已经走到哪一刻（0..``WAIT_CYCLE_MS``）。每张卡的位置、
    角度由 :func:`presentation.qt.scan_card.wait_poses_at` 给出——与 Widgets 的
    ``ScanWaitStack`` 读同一条纯函数，因此两边在任何时刻都摊在同一个角度上。

    整张牌的投影、暗缝、卡面、压暗与亮边都由 :func:`scan_card._render_wait_sprites` 预渲染
    成位图（Widgets 侧同一份），这里每帧只旋转着贴；最上面那张再画一层粒子。
    """

    def __init__(self, parent=None) -> None:  # noqa: ANN001 - QML 构造
        super().__init__(parent)
        self._elapsed = 0.0
        self._sprites: tuple[QPixmap, ...] = ()
        self._sprites_key: tuple[int, int, float] | None = None
        self._ratio = 1.0
        self.setAntialiasing(True)
        self.setOpaquePainting(False)
        self.widthChanged.connect(self._invalidate)
        self.heightChanged.connect(self._invalidate)
        self.windowChanged.connect(self._on_window_changed)
        self.setImplicitWidth(WAIT_STACK_WIDTH)
        self.setImplicitHeight(WAIT_STACK_HEIGHT)

    @Property(float, notify=None)
    def elapsedMs(self) -> float:
        return self._elapsed

    @elapsedMs.setter
    def elapsedMs(self, value: float) -> None:
        value = float(value) % max(1.0, float(WAIT_CYCLE_MS))
        if value != self._elapsed:
            self._elapsed = value
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return QSize(WAIT_STACK_WIDTH, WAIT_STACK_HEIGHT)

    def _invalidate(self) -> None:
        self._sprites_key = None
        self.update()

    def _on_window_changed(self) -> None:
        ratio = _screen_ratio()
        if ratio != self._ratio:
            self._ratio = ratio
            self._sprites_key = None
            self.update()

    def _deck_sprites(self) -> tuple[QPixmap, ...]:
        """这一叠的预渲染图（第 0 张在最上面）：尺寸或像素比变化时才重建。"""
        key = (CARD_WIDTH, CARD_HEIGHT, round(self._ratio, 3))
        if self._sprites_key != key or not self._sprites:
            self._sprites = _render_wait_sprites(*key)
            self._sprites_key = key
        return self._sprites

    def paint(self, painter: QPainter) -> None:
        """按这一刻的姿态把预渲染好的整张卡旋转着贴上去；最上面那张最后落笔。"""
        sprites = self._deck_sprites()
        if not sprites:
            return
        #: Widgets 的 ``ScanWaitStack.paintEvent`` 只开抗锯齿、不开平滑缩放；这里保持
        #: 同一组提示，旋转后的卡片边缘才落在同一批像素上。
        painter.setRenderHint(QPainter.Antialiasing, True)
        centre = QPointF(self.width() / 2.0, self.height() / 2.0)
        half_width = float(CARD_WIDTH) / 2.0
        half_height = float(CARD_HEIGHT) / 2.0
        pad = float(_WAIT_SPRITE_PAD)
        poses = wait_poses_at(self._elapsed)
        # 卡片按 0（最上面）到 6（最底下）叠放：与下面那张姿态完全相同时被严丝合缝地
        # 盖住，画了也看不见。反过来从底下往上画，只画看得见的。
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
        _paint_card_particles(painter, card, (self._elapsed / _PARTICLE_PERIOD_MS) % 1.0)
        painter.restore()


def register_card_types() -> None:
    """把卡片、投影、“查找设备”卡面与等待牌堆注册给 QML；已注册过时什么也不做。"""
    global _card_registered
    if _card_registered:
        return
    qmlRegisterType(CardFrontPainted, CARD_URI, 1, 0, "CardFrontPainted")
    qmlRegisterType(CardShadowPainted, CARD_URI, 1, 0, "CardShadowPainted")
    qmlRegisterType(ScanCardPainted, CARD_URI, 1, 0, "ScanCardPainted")
    qmlRegisterType(WaitDeckPainted, CARD_URI, 1, 0, "WaitDeckPainted")
    _card_registered = True
