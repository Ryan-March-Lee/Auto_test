"""发牌、翻牌与收牌场景：Widgets 与 Quick 读取同一份时间轴与画法。

:class:`DealScene` 是一次冻结的画面输入：资产、落点、已翻开状态与时间。
Widgets 的 :class:`~presentation.qt.card_deal_animation.CardDealAnimation` 在自己的
``paintEvent`` 里建一份它，``presentation.qt.quick.card_paint_types.CardDealPainted`` 在
QML 的 ``QQuickPaintedItem`` 里建同一份。两端的弧线、缩放、角度、翻面与牌背粒子因此
读同一份代码，不再各写一套时间轴。

:class:`CardDealItem` 描述一张牌的资产、落点与身份；所有时间常量（发牌、翻牌、收牌两段）
都定义在这里。本模块只画画面与算时间：不持有 ``QWidget``、不连信号、不读页面状态，
也不导入宿主模块。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap

from .card_assets import CardAsset
from .photon_card import PARTICLE_PERIOD_MS, paint_photon_particles

__all__ = [
    "CardDealItem",
    "DealScene",
    "DEAL_ARC_LIFT",
    "DEAL_DECK_DEPTH",
    "DEAL_FLY_MS",
    "DEAL_FRAME_MS",
    "DEAL_FRONT_SOURCE_ASSET",
    "DEAL_FRONT_SOURCE_SCREENSHOT",
    "DEAL_PHASE_DEALING",
    "DEAL_PHASE_FINISHED",
    "DEAL_PHASE_FLIPPING",
    "DEAL_PHASE_FLIPPING_BACK",
    "DEAL_PHASE_IDLE",
    "DEAL_PHASE_RETURNING",
    "DEAL_PHASE_SETTLING",
    "DEAL_SETTLE_MS",
    "DEAL_STAGGER_MS",
    "DEAL_START_ANGLE",
    "DEAL_START_SCALE",
    "DIRECTION_DEAL",
    "DIRECTION_RETURN",
    "FLIP_MS",
    "FLIP_STAGGER_MS",
    "RETURN_FLIP_MS",
    "RETURN_FLIP_STAGGER_MS",
    "RETURN_FLY_MS",
    "RETURN_FLY_STAGGER_MS",
]

# ---- 时间轴 ------------------------------------------------------------------

#: 每张牌从牌堆飞到结果位的时长。
DEAL_FLY_MS = 320
#: 相邻两张开始发牌的间隔：牌是一张张出去的，不是整把一起飞。
DEAL_STAGGER_MS = 70
#: 飞行弧线在起点与落点连线中点之上再抬多高（px）：从下方牌堆抛上来，有一点弧。
DEAL_ARC_LIFT = 36.0
#: 起飞时的缩放与角度：牌从牌堆里被抽出来时略小、略歪。
DEAL_START_SCALE = 0.84
DEAL_START_ANGLE = 7.0
#: 最后一张落定后停一下，再开始翻第一张。
DEAL_SETTLE_MS = 140
#: 一张牌翻面的时长与相邻两张开始翻的间隔。
FLIP_MS = 260
FLIP_STAGGER_MS = 105
#: 发牌动画的帧间隔（约 60fps）：每帧只旋转/缩放着贴图。
DEAL_FRAME_MS = 16
#: 收牌（按“返回”）时间轴，严格分成两段：先把所有牌翻回背面，再一起飞回牌堆。
#: 翻面阶段与飞行阶段各自有“一张的时长”和“相邻两张的间隔”。最后一张先翻，
#: 全部翻完后最后一张先飞，回到牌堆的牌按顺序叠回去。
RETURN_FLIP_MS = 230
RETURN_FLIP_STAGGER_MS = 60
RETURN_FLY_MS = 300
RETURN_FLY_STAGGER_MS = 55
#: 牌背上绿色粒子的相位错开量（粒子一轮是 :data:`photon_card.PARTICLE_PERIOD_MS`）：
#: 相邻两张差 0.13 轮，六张牌不会一起亮、一起灭。
_BACK_PARTICLE_PHASE_STEP = 0.13
#: 牌堆最多叠几张：发走一张，剩下的少一层，看得出“牌是从这叠里出去的”。
DEAL_DECK_DEPTH = 3
#: 发牌/翻牌阶段名：运行时日志与 :meth:`CardDealAnimation.diagnostics` 使用固定名称。
DEAL_PHASE_IDLE = "idle"
DEAL_PHASE_DEALING = "dealing"
DEAL_PHASE_SETTLING = "settling"
DEAL_PHASE_FLIPPING = "flipping"
DEAL_PHASE_FINISHED = "finished"
#: 收牌（按“返回”）的第一段：所有牌先原地翻回背面。
DEAL_PHASE_FLIPPING_BACK = "flipping-back"
#: 收牌（按“返回”）的第二段：翻完的牌沿发牌弧线飞回牌堆。
DEAL_PHASE_RETURNING = "returning"
#: 动画方向（诊断字段 ``direction``）：``deal`` 是发牌/翻牌，``return`` 是收牌。
DIRECTION_DEAL = "deal"
DIRECTION_RETURN = "return"
#: 发牌正面的来源（诊断字段 ``front_source``）：默认由卡片资产渲染；``screenshot``
#: 是面板的排障回退（旧 ``QWidget.grab()`` 截图），不作为长期路径。
DEAL_FRONT_SOURCE_ASSET = "asset"
DEAL_FRONT_SOURCE_SCREENSHOT = "screenshot"

# ---- 投影 --------------------------------------------------------------------

#: 用几层逐渐收窄的描边叠出投影柔边（Qt 没有便宜的模糊）。
_SHADOW_LAYERS = 5
#: 投影相对卡片向下偏移的像素。
_SHADOW_DROP = 3


@dataclass(frozen=True)
class CardDealItem:
    """发牌动画的一张牌：画面、落点与身份，全是只读数据。

    ``index`` 是这一张在整组里的位置，必须构成 ``0..N-1`` 的连续编号（面板里就是
    卡片在结果区里的显示顺序）。动画按 ``index`` 排序发牌、翻牌，并在翻开时通过
    :attr:`CardDealAnimation.card_revealed` 原样交回，页面据此恢复对应的真实卡片；
    编号必须连续，页面才能把交回的 ``index`` 直接当作卡片列表的下标。``target_rect``
    是覆盖层坐标；动画开始时复制一份，之后调用方再改也不会影响已经开始的画面。
    """

    asset: CardAsset
    target_rect: QRectF
    index: int


def _ease_out_cubic(phase: float) -> float:
    """发牌飞行的缓动：起步快、落点慢，牌是“放”到结果位上的。"""
    phase = max(0.0, min(1.0, float(phase)))
    return 1.0 - (1.0 - phase) ** 3


@lru_cache(maxsize=16)
def _render_shadow(
    width: int, height: int, radius: float, margin: int, ratio: float
) -> QPixmap:
    """一张卡片的投影：比卡片四边各大 ``margin``，每帧只平移着贴。

    资产（:class:`~presentation.qt.card_assets.CardAsset`）只含卡片本身，投影要画在
    卡片外面，因此动画按 ``shadow_margin`` 预留边距并在这里预渲染一次。键里带屏幕
    像素比，高分屏不会把柔边贴成糊的。
    """
    pad = max(0, int(margin))
    pixmap = QPixmap(
        QSize(
            max(1, round((width + 2 * pad) * ratio)),
            max(1, round((height + 2 * pad) * ratio)),
        )
    )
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
        painter.drawRoundedRect(card, radius, radius)
    painter.end()
    return pixmap


@lru_cache(maxsize=8)
def _card_silhouette(width: float, height: float, radius: float) -> QPainterPath:
    """卡片圆角轮廓（只读缓存）：牌背粒子每帧都按它裁一次，不重画路径。"""
    path = QPainterPath()
    path.addRoundedRect(QRectF(0.0, 0.0, width, height), radius, radius)
    return path


class DealScene:
    """发牌/收牌画面的一次冻结输入：资产、落点、时间与可见区域。

    这一层只画画面，不持有 ``QWidget``、不连信号、不读页面状态：
    :class:`CardDealAnimation` 在自己的 ``paintEvent`` 里建一份它，
    ``presentation.qt.quick.card_paint_types.CardDealPainted`` 在 QML 的
    ``QQuickPaintedItem`` 里建同一份。两端的弧线、缩放、角度、翻面与牌背粒子因此
    读同一份代码，不再各写一套时间轴。

    ``bounds`` 是覆盖层自己的矩形（可见性判断用），``device_pixel_ratio`` 由调用方
    给出（QML 绘制项不能再去问窗口）。
    """

    def __init__(
        self,
        items: Sequence[CardDealItem],
        *,
        deck: QPointF,
        elapsed: float = 0.0,
        direction: str = DIRECTION_DEAL,
        revealed: Sequence[bool] | None = None,
        clip: QRectF | None = None,
        deck_extent: tuple[float, float] | None = None,
        device_pixel_ratio: float = 1.0,
        bounds: QRectF | None = None,
    ) -> None:
        self.items = list(items)
        self.revealed = (
            list(revealed)
            if revealed is not None
            else [False] * len(self.items)
        )
        self.deck = QPointF(deck)
        self.elapsed = float(elapsed)
        self.direction = direction
        self.clip = QRectF(clip) if clip is not None else None
        self.deck_extent = deck_extent
        self.device_pixel_ratio = float(device_pixel_ratio) or 1.0
        self.bounds = QRectF(bounds) if bounds is not None else QRectF()

    # ---- 时间轴 ---------------------------------------------------------

    def duration_ms(self) -> float:
        count = len(self.items)
        if count <= 0:
            return 0.0
        if self.direction == DIRECTION_RETURN:
            return float(
                self._return_flip_end_ms()
                + (count - 1) * RETURN_FLY_STAGGER_MS
                + RETURN_FLY_MS
            )
        deal_end = (count - 1) * DEAL_STAGGER_MS + DEAL_FLY_MS
        return float(
            deal_end + DEAL_SETTLE_MS + (count - 1) * FLIP_STAGGER_MS + FLIP_MS
        )

    def _return_flip_end_ms(self) -> float:
        count = len(self.items)
        if count <= 0:
            return 0.0
        return float((count - 1) * RETURN_FLIP_STAGGER_MS + RETURN_FLIP_MS)

    def phase_at(self, elapsed_ms: float | None = None) -> str:
        count = len(self.items)
        if count <= 0:
            return DEAL_PHASE_IDLE
        elapsed = self.elapsed if elapsed_ms is None else float(elapsed_ms)
        if self.direction == DIRECTION_RETURN:
            if elapsed < self._return_flip_end_ms():
                return DEAL_PHASE_FLIPPING_BACK
            if elapsed < self.duration_ms():
                return DEAL_PHASE_RETURNING
            return DEAL_PHASE_FINISHED
        deal_end = (count - 1) * DEAL_STAGGER_MS + DEAL_FLY_MS
        if elapsed < deal_end:
            return DEAL_PHASE_DEALING
        if elapsed < deal_end + DEAL_SETTLE_MS:
            return DEAL_PHASE_SETTLING
        if elapsed < self.duration_ms():
            return DEAL_PHASE_FLIPPING
        return DEAL_PHASE_FINISHED

    def deal_progress(self, index: int, elapsed_ms: float | None = None) -> float:
        if index < 0 or index >= len(self.items):
            return 0.0
        elapsed = self.elapsed if elapsed_ms is None else float(elapsed_ms)
        local = elapsed - index * DEAL_STAGGER_MS
        return max(0.0, min(1.0, local / DEAL_FLY_MS))

    def flip_progress(self, index: int, elapsed_ms: float | None = None) -> float:
        if index < 0 or index >= len(self.items):
            return 0.0
        elapsed = self.elapsed if elapsed_ms is None else float(elapsed_ms)
        count = len(self.items)
        deal_end = (count - 1) * DEAL_STAGGER_MS + DEAL_FLY_MS
        start = deal_end + DEAL_SETTLE_MS + index * FLIP_STAGGER_MS
        return max(0.0, min(1.0, (elapsed - start) / FLIP_MS))

    def return_flip_progress(
        self, index: int, elapsed_ms: float | None = None
    ) -> float:
        if index < 0 or index >= len(self.items):
            return 0.0
        elapsed = self.elapsed if elapsed_ms is None else float(elapsed_ms)
        slot = len(self.items) - 1 - index
        start = slot * RETURN_FLIP_STAGGER_MS
        return max(0.0, min(1.0, (elapsed - start) / RETURN_FLIP_MS))

    def return_fly_progress(
        self, index: int, elapsed_ms: float | None = None
    ) -> float:
        if index < 0 or index >= len(self.items):
            return 0.0
        elapsed = self.elapsed if elapsed_ms is None else float(elapsed_ms)
        slot = len(self.items) - 1 - index
        start = self._return_flip_end_ms() + slot * RETURN_FLY_STAGGER_MS
        return max(0.0, min(1.0, (elapsed - start) / RETURN_FLY_MS))

    # ---- 几何 -----------------------------------------------------------

    def _target_rect(self, index: int) -> QRectF:
        if index < 0 or index >= len(self.items):
            return QRectF()
        return QRectF(self.items[index].target_rect)

    def _flight_center(self, index: int, progress: float) -> QPointF:
        target = self._target_rect(index).center()
        start = self.deck
        control = QPointF(
            (start.x() + target.x()) / 2.0,
            min(start.y(), target.y()) - DEAL_ARC_LIFT,
        )
        eased = _ease_out_cubic(progress)
        inverse = 1.0 - eased
        return QPointF(
            start.x() * inverse * inverse
            + control.x() * 2.0 * inverse * eased
            + target.x() * eased * eased,
            start.y() * inverse * inverse
            + control.y() * 2.0 * inverse * eased
            + target.y() * eased * eased,
        )

    def _return_flight_center(self, index: int, progress: float) -> QPointF:
        target = self._target_rect(index).center()
        deck = self.deck
        control = QPointF(
            (target.x() + deck.x()) / 2.0,
            min(target.y(), deck.y()) - DEAL_ARC_LIFT,
        )
        eased = _ease_out_cubic(progress)
        inverse = 1.0 - eased
        return QPointF(
            target.x() * inverse * inverse
            + control.x() * 2.0 * inverse * eased
            + deck.x() * eased * eased,
            target.y() * inverse * inverse
            + control.y() * 2.0 * inverse * eased
            + deck.y() * eased * eased,
        )

    # ---- 绘制 -----------------------------------------------------------

    def _draw_surface(
        self,
        painter: QPainter,
        rect: QRectF,
        pixmap: QPixmap,
        asset: CardAsset,
        angle: float = 0.0,
        *,
        particle_phase: float | None = None,
    ) -> bool:
        if pixmap.isNull() or not self._is_visible_draw(painter, rect, asset):
            return False
        ratio = self.device_pixel_ratio
        shadow = _render_shadow(
            int(asset.width),
            int(asset.height),
            float(asset.radius),
            int(asset.shadow_margin),
            ratio,
        )
        painter.save()
        painter.translate(rect.center())
        painter.rotate(float(angle))
        painter.scale(
            rect.width() / float(asset.width),
            rect.height() / float(asset.height),
        )
        painter.translate(-asset.width / 2.0, -asset.height / 2.0)
        margin = float(asset.shadow_margin)
        painter.drawPixmap(
            QPointF(-margin, -margin + float(_SHADOW_DROP)),
            shadow,
        )
        painter.drawPixmap(QPointF(0.0, 0.0), pixmap)
        if particle_phase is not None:
            self._paint_back_particles(painter, asset, particle_phase)
        painter.restore()
        return True

    def _paint_back_particles(
        self, painter: QPainter, asset: CardAsset, phase: float
    ) -> None:
        card = QRectF(0.0, 0.0, float(asset.width), float(asset.height))
        painter.save()
        painter.setClipPath(
            _card_silhouette(
                float(asset.width), float(asset.height), float(asset.radius)
            )
        )
        paint_photon_particles(painter, card, phase)
        painter.restore()

    def _back_particle_phase(self, index: int) -> float:
        return (
            self.elapsed / float(PARTICLE_PERIOD_MS)
            + index * _BACK_PARTICLE_PHASE_STEP
        ) % 1.0

    def _draw_back(
        self,
        painter: QPainter,
        rect: QRectF,
        asset: CardAsset,
        angle: float = 0.0,
        *,
        index: int = 0,
    ) -> bool:
        phase = self._back_particle_phase(index) if asset.back_particles else None
        return self._draw_surface(
            painter, rect, asset.back, asset, angle, particle_phase=phase
        )

    def _draw_front(self, painter: QPainter, rect: QRectF, index: int) -> bool:
        if index < 0 or index >= len(self.items):
            return False
        return self._draw_surface(
            painter, rect, self.items[index].asset.front, self.items[index].asset
        )

    def _is_visible_draw(
        self, painter: QPainter, rect: QRectF, asset: CardAsset
    ) -> bool:
        if rect.width() <= 0.0 or rect.height() <= 0.0:
            return False
        pad = float(asset.shadow_margin)
        padded = rect.adjusted(-pad, -pad, pad, pad)
        visible = painter.clipBoundingRect()
        if visible.isNull():
            visible = QRectF(self.bounds)
        return padded.intersects(visible)

    def paint(self, painter: QPainter) -> int:
        """画这一帧，返回真的画到可见区域的牌数（镜头外的不算）。"""
        if not self.items:
            return 0
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if self.direction == DIRECTION_RETURN:
            return self._paint_return(painter)
        count = len(self.items)
        drawn = 0
        dealt = sum(
            1 for index in range(count) if self.deal_progress(index) > 0.0
        )
        remaining = count - dealt
        if remaining > 0:
            deck_asset = self.items[0].asset
            for depth in range(min(DEAL_DECK_DEPTH, remaining) - 1, -1, -1):
                rect = QRectF(
                    self.deck.x() - deck_asset.width / 2.0,
                    self.deck.y() - deck_asset.height / 2.0 - depth * 2.0,
                    float(deck_asset.width),
                    float(deck_asset.height),
                )
                if self._draw_back(painter, rect, deck_asset, index=depth):
                    drawn += 1
        clip = self._cards_clip_rect()
        for index in range(count):
            if self.revealed[index]:
                continue
            deal = self.deal_progress(index)
            if deal <= 0.0:
                continue
            target = self._target_rect(index)
            if clip is not None and not clip.intersects(target):
                continue
            if deal < 1.0:
                eased = _ease_out_cubic(deal)
                scale = DEAL_START_SCALE + (1.0 - DEAL_START_SCALE) * eased
                angle = (
                    DEAL_START_ANGLE
                    * (1.0 - eased)
                    * (1.0 if index % 2 == 0 else -1.0)
                )
                width = target.width() * scale
                height = target.height() * scale
                center = self._flight_center(index, deal)
                rect = QRectF(
                    center.x() - width / 2.0,
                    center.y() - height / 2.0,
                    width,
                    height,
                )
                painted = self._draw_back(
                    painter, rect, self.items[index].asset, angle, index=index
                )
            else:
                painted = self._paint_settled(painter, target, index, clip)
            if painted:
                drawn += 1
        return drawn

    def _paint_return(self, painter: QPainter) -> int:
        count = len(self.items)
        drawn = 0
        landed = sum(
            1
            for index in range(count)
            if self.return_fly_progress(index) >= 1.0
        )
        deck_layers = min(DEAL_DECK_DEPTH, landed)
        deck_asset = self.items[0].asset
        deck_width, deck_height = self.deck_extent or (
            float(deck_asset.width),
            float(deck_asset.height),
        )
        for depth in range(deck_layers - 1, -1, -1):
            rect = QRectF(
                self.deck.x() - deck_width / 2.0,
                self.deck.y() - deck_height / 2.0 - depth * 2.0,
                deck_width,
                deck_height,
            )
            if self._draw_back(painter, rect, deck_asset, index=depth):
                drawn += 1
        clip = self._cards_clip_rect()
        for index in range(count - 1, -1, -1):
            target = self._target_rect(index)
            fly = self.return_fly_progress(index)
            if fly >= 1.0:
                continue
            if clip is not None and not clip.intersects(target):
                continue
            flip = self.return_flip_progress(index)
            if flip < 1.0:
                if clip is not None:
                    painter.save()
                    painter.setClipRect(clip, Qt.IntersectClip)
                try:
                    painted = self._paint_flip(painter, target, index, 1.0 - flip)
                finally:
                    if clip is not None:
                        painter.restore()
            else:
                eased = _ease_out_cubic(fly)
                scale = 1.0 - (1.0 - DEAL_START_SCALE) * eased
                angle = (
                    DEAL_START_ANGLE
                    * eased
                    * (1.0 if index % 2 == 0 else -1.0)
                )
                width = target.width() * scale
                height = target.height() * scale
                center = self._return_flight_center(index, fly)
                rect = QRectF(
                    center.x() - width / 2.0,
                    center.y() - height / 2.0,
                    width,
                    height,
                )
                painted = self._draw_back(
                    painter, rect, self.items[index].asset, angle, index=index
                )
            if painted:
                drawn += 1
        return drawn

    def _paint_settled(
        self, painter: QPainter, target: QRectF, index: int, clip: QRectF | None
    ) -> bool:
        if clip is not None:
            painter.save()
            painter.setClipRect(clip, Qt.IntersectClip)
        try:
            flip = self.flip_progress(index)
            if flip <= 0.0:
                return self._draw_back(
                    painter, target, self.items[index].asset, index=index
                )
            if flip < 1.0:
                return self._paint_flip(painter, target, index, flip)
            return self._draw_front(painter, target, index)
        finally:
            if clip is not None:
                painter.restore()

    def _cards_clip_rect(self) -> QRectF | None:
        if self.clip is None or self.clip.isEmpty():
            return None
        return QRectF(self.clip)

    def _paint_flip(
        self, painter: QPainter, target: QRectF, index: int, progress: float
    ) -> bool:
        asset = self.items[index].asset
        squeeze = abs(math.cos(math.pi * progress))
        squeeze = max(0.035, squeeze)
        grow = 1.0 + 0.04 * math.sin(math.pi * progress)
        width = target.width() * squeeze
        height = target.height() * grow
        rect = QRectF(
            target.center().x() - width / 2.0,
            target.center().y() - height / 2.0,
            width,
            height,
        )
        if progress < 0.5:
            painted = self._draw_back(painter, rect, asset, index=index)
        else:
            painted = self._draw_front(painter, rect, index)
        shade = round(70 * math.sin(math.pi * progress))
        if shade:
            path = QPainterPath()
            radius = max(1.0, asset.radius * (rect.width() / asset.width))
            path.addRoundedRect(rect, radius, radius)
            painter.fillPath(path, QColor(0, 0, 0, shade))
        return painted


