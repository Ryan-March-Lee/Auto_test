"""排布页电源卡片 → 电源配置页通道卡片的过渡覆盖层。

离开“仪器排布”页时，页面先把除电源卡片以外的内容淡出；切到“电源配置”页后，
本覆盖层接管画面：卡片的展开画法与 QML 的 ``PowerCardMorphPainted`` 共用
:mod:`presentation.qt.power_card_morph_scene` 里的同一份实现。覆盖层本身只负责
宿主适配：铺满父页面、按时间推进进度、结束时交出 :attr:`finished`。

覆盖层只在 GUI 线程创建，必须在父页面已经完成布局之后调用 :meth:`start`。
"""

from __future__ import annotations

from typing import Iterable

from PySide6.QtCore import (
    QEasingCurve,
    QRectF,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QWidget

from .power_card_morph_scene import PowerCardMorphItem, paint_power_card_morph

__all__ = ["PowerCardMorphOverlay"]

#: 卡片展开的时长：比排布页入场短一些，落位后立即交给真实页面。
_MORPH_MS = 520


class PowerCardMorphOverlay(QWidget):
    """铺满父页面的覆盖层：画布底色 + 逐张展开的电源卡片。"""

    finished = Signal()

    def __init__(
        self,
        parent: QWidget,
        items: Iterable[PowerCardMorphItem],
        *,
        duration_ms: int = _MORPH_MS,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("powerCardMorphOverlay")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._items = [item for item in items if not item.target.isEmpty()]
        self._progress = 0.0
        self._done = False
        self._animation = QVariantAnimation(self)
        self._animation.setDuration(max(1, int(duration_ms)))
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setEasingCurve(QEasingCurve.InOutCubic)
        self._animation.valueChanged.connect(self._on_value)
        self._animation.finished.connect(self._finish)

    # ---- 状态 -------------------------------------------------------------

    def items(self) -> tuple[PowerCardMorphItem, ...]:
        return tuple(self._items)

    def progress(self) -> float:
        return float(self._progress)

    def start(self) -> None:
        self.show()
        self.raise_()
        self._animation.start()

    def finish_now(self) -> None:
        """立即落到终态并只发一次 ``finished``（测试与点击跳过使用）。"""
        self._animation.stop()
        self._progress = 1.0
        self.update()
        self._finish()

    def _on_value(self, value: object) -> None:
        self._progress = max(0.0, min(1.0, float(value)))
        self.update()

    def _finish(self) -> None:
        if self._done:
            return
        self._done = True
        self._progress = 1.0
        self.update()
        self.finished.emit()

    # ---- 绘制 -------------------------------------------------------------

    def paintEvent(self, event) -> None:
        if not self._items:
            return
        painter = QPainter(self)
        try:
            paint_power_card_morph(
                painter, self._items, self._progress, QRectF(self.rect())
            )
        finally:
            painter.end()
