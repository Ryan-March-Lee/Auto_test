"""Qt Agg 画布与 Widgets 绘图宿主。

共享绘图内核（面板规格、艺术家、视窗、目标带与背景缓存）在
:mod:`presentation.qt.plot_figure`；本模块只提供“什么时候画”的 Qt Agg 画布
（:class:`_DeferredCanvas`）与 Widgets 宿主 :class:`RealTimePlotWidget`（滚动区、
频点胶片条、绘制节流与滚轮转发）。
"""

from __future__ import annotations

from typing import Any, Sequence

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from .frequency_filmstrip import FrequencyFilmstrip
from .plot_figure import PlotFigure
from .theme import MOTION_REVEAL_MS, set_button_variant

__all__ = ["RealTimePlotWidget"]

#: 背景重建防抖：拖拽窗口时只重建一次，而不是每个 resize 事件都整图绘制。
_BACKGROUND_DEBOUNCE_MS = 160
#: 页面显示后延迟重建：等切页过渡播完，再付这一次整图绘制的钱。
_BACKGROUND_SHOW_DEFER_MS = MOTION_REVEAL_MS + 16

class _DeferredCanvas(FigureCanvas):
    """只决定“什么时候画”：隐藏只记待办，可见交给绘图控件 blit 或延迟重建。

    一张四宫格图的整图 Agg 绘制要 300–500ms。这里不再让 matplotlib 在任何
    ``draw_idle`` / ``resizeEvent`` 里立刻排队整图绘制：

    - 不可见：只记 ``_draw_pending``，页面第一次显示时再处理；
    - 可见：把背景标记为脏，并防抖后重建（数据更新走绘图控件的 blit，不经过这里）；
    - 显示瞬间：消费掉待办后交给所有者决定“立即 blit”还是“等过渡结束再重建”。

    防抖与延迟用的是同一个单次定时器；页面重新隐藏时停止，不在后台重建。
    """

    def __init__(self, figure: Figure) -> None:
        super().__init__(figure)
        self._owner: Any | None = None
        self._rebuild_timer = QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.timeout.connect(self._on_rebuild_timeout)

    # ---- 所有者 -------------------------------------------------------------

    def bind_owner(self, owner: Any | None) -> None:
        """绑定持有背景缓存的绘图控件；只存引用，不拥有它。"""
        self._owner = owner

    # ---- 调度 ---------------------------------------------------------------

    def schedule_rebuild(self, delay_ms: int | None = None) -> None:
        """安排一次背景重建；``None`` 使用防抖间隔。"""
        interval = _BACKGROUND_DEBOUNCE_MS if delay_ms is None else int(delay_ms)
        if interval < 0:
            raise ValueError("重建延迟不能为负数")
        if self._owner is None:
            return
        self._rebuild_timer.start(interval)

    def cancel_rebuild(self) -> None:
        """取消尚未执行的重建；重复调用是幂等的。"""
        self._rebuild_timer.stop()

    def has_pending_rebuild(self) -> bool:
        """是否有排队的背景重建。"""
        return self._rebuild_timer.isActive()

    def clear_pending_draw(self) -> None:
        """消费 matplotlib 的 ``_draw_pending``，防止 paintEvent 里再排一次整图绘制。"""
        self._draw_pending = False

    # ---- 绘制入口 -----------------------------------------------------------

    def draw_idle(self) -> None:
        """隐藏时不排队；可见时改成“背景置脏 + 防抖重建”。"""
        if not self.isVisible():
            self._draw_pending = True
            return
        owner = self._owner
        if owner is None:
            super().draw_idle()
            return
        owner.invalidate_background()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        # paintEvent 会调用 matplotlib 的 ``_draw_idle``；先消费待办，改为 blit / 延迟重建。
        self.clear_pending_draw()
        owner = self._owner
        if owner is not None:
            owner.on_canvas_shown()

    def hideEvent(self, event: Any) -> None:
        self._rebuild_timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event: Any) -> None:
        # FigureCanvasQT.resizeEvent 会更新 figure 尺寸并调用 self.draw_idle()（已重写）。
        super().resizeEvent(event)
        self.clear_pending_draw()
        owner = self._owner
        if owner is not None and self.isVisible():
            owner.invalidate_background()

    def _on_rebuild_timeout(self) -> None:
        owner = self._owner
        if owner is not None and self.isVisible():
            owner.rebuild_background()

class RealTimePlotWidget(QWidget, PlotFigure):
    """Widgets host for the shared plot figure."""

    prev_clicked = Signal()
    next_clicked = Signal()
    frequency_selected = Signal(float)
    DRAW_INTERVAL_MS = 100

    def __init__(self, show_nav_buttons=False, panels=None):
        super().__init__()
        self.setObjectName("plotPanel")
        self.show_nav_buttons = show_nav_buttons
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QScrollArea.NoFrame)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._canvas_host = QWidget()
        self._canvas_layout = QVBoxLayout(self._canvas_host)
        self._canvas_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll_area.setWidget(self._canvas_host)
        self._render_pending = False
        self._draw_timer = QTimer(self)
        self._draw_timer.setSingleShot(True)
        self._draw_timer.setInterval(self.DRAW_INTERVAL_MS)
        self._draw_timer.timeout.connect(self._flush_draw)
        self._draw_ready = True
        self._draw_pending = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)
        if show_nav_buttons:
            row = QHBoxLayout()
            row.setSpacing(8)
            nav_label = QLabel("频点浏览")
            nav_label.setProperty("role", "hint")
            row.addWidget(nav_label)
            self.nav_prev_btn = QPushButton("◀")
            self.nav_next_btn = QPushButton("▶")
            for button in (self.nav_prev_btn, self.nav_next_btn):
                set_button_variant(button, "secondary")
                button.setMinimumSize(34, 28)
                button.setMaximumSize(34, 28)
            self.nav_prev_btn.setToolTip("上一个频点")
            self.nav_next_btn.setToolTip("下一个频点")
            self.nav_prev_btn.clicked.connect(self.prev_clicked.emit)
            self.nav_next_btn.clicked.connect(self.next_clicked.emit)
            row.addWidget(self.nav_prev_btn)
            self.frequency_filmstrip = FrequencyFilmstrip(self)
            self.frequency_filmstrip.frequency_selected.connect(self.frequency_selected.emit)
            row.addWidget(self.frequency_filmstrip, 1)
            row.addWidget(self.nav_next_btn)
            layout.addLayout(row)
        layout.addWidget(self.scroll_area, 1)
        self.setFocusPolicy(Qt.WheelFocus)
        self._init_plot(panels)

    def _create_canvas(self, figure):
        canvas = _DeferredCanvas(figure)
        canvas.bind_owner(self)
        canvas.setMinimumSize(480, 340)
        return canvas

    def _mount_canvas(self, canvas):
        self._canvas_layout.addWidget(canvas)
        canvas.installEventFilter(self)

    def _discard_canvas(self) -> None:
        canvas = self.canvas
        if canvas is None:
            return
        canvas.cancel_rebuild()
        canvas.bind_owner(None)
        canvas.removeEventFilter(self)
        self._canvas_layout.removeWidget(canvas)
        canvas.hide()
        canvas.deleteLater()

    def _frame_size(self) -> tuple[int, int]:
        return self.canvas.width(), self.canvas.height()

    def set_measured_frequencies(self, frequencies: Sequence[float], current_index: int = 0) -> None:
        """同步已收到数据的频点（不是配置中的计划频点）。"""
        self.set_frequencies(frequencies, current_index)

    def set_frequencies(self, frequencies: Sequence[float], current_index: int = 0) -> None:
        filmstrip = getattr(self, "frequency_filmstrip", None)
        if filmstrip is not None:
            filmstrip.set_frequencies(frequencies, current_index)

    def invalidate_background(self) -> None:
        self._static_dirty = True
        if self.canvas.isVisible():
            self.canvas.schedule_rebuild()
        else:
            self.canvas.draw_idle()

    def on_canvas_shown(self) -> None:
        if self._background_valid():
            self._blit()
        else:
            self.canvas.schedule_rebuild(_BACKGROUND_SHOW_DEFER_MS)

    def rebuild_background(self) -> None:
        if not self.canvas.isVisible() or min(self._frame_size()) <= 0:
            return
        if not self._background_valid():
            self._rebuild_frame()
            self.canvas.clear_pending_draw()
        self._render_pending = False
        self._blit()

    def _blit(self) -> None:
        if not self._background_valid():
            self.rebuild_background()
            return
        self._draw_dynamic()
        self.canvas.blit(self.figure.bbox)

    def _render(self) -> None:
        """真正渲染一帧：隐藏只记待办；可见时 blit，背景失效才重建。"""
        if not self.canvas.isVisible():
            self._render_pending = True
            return
        if self._background_valid():
            self._render_pending = False
            self._blit()
        else:
            self.rebuild_background()

    # -- 重绘节流 -----------------------------------------------------------

    def _request_draw(self) -> None:
        """最多每 :attr:`DRAW_INTERVAL_MS` 真正渲染一次，期间只记住“还要画”。"""
        if self._draw_ready:
            self._draw_ready = False
            self._render()
            self._draw_timer.start()
        else:
            self._draw_pending = True

    def _flush_draw(self) -> None:
        self._draw_ready = True
        if self._draw_pending:
            self._draw_pending = False
            self._request_draw()

    def wheelEvent(self, event):
        bar = self.scroll_area.verticalScrollBar()
        step = 50
        delta = -step if event.angleDelta().y() > 0 else step
        bar.setValue(max(bar.minimum(), min(bar.maximum(), bar.value() + delta)))
        event.accept()

    def eventFilter(self, source, event):
        if source == self.canvas and event.type() == QEvent.Type.Wheel:
            self.wheelEvent(event)
            return True
        return super().eventFilter(source, event)
