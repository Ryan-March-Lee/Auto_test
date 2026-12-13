"""Qt Quick plot surface hosted by the Widgets entry point."""

from PySide6.QtCore import QEvent, Signal

from ..theme import TOKENS
from .host import QuickHost
from .plot import _AggPlot


class QuickPlotWidget(QuickHost, _AggPlot):
    """Plot surface hosted by the Widgets entry point."""

    prev_clicked = Signal()
    next_clicked = Signal()
    frequency_selected = Signal(float)

    def __init__(self, parent=None, panels=None, *, draw_interval_ms=_AggPlot.DRAW_INTERVAL_MS,
                 show_nav_buttons=False):
        super().__init__(parent)
        self.setObjectName("quickPlotPanel")
        self.setMinimumSize(480, 370)
        self._setup_frame("plot", draw_interval_ms)
        self._adapter.previous_requested.connect(self.prev_clicked)
        self._adapter.next_requested.connect(self.next_clicked)
        self._adapter.frequency_selected.connect(self.frequency_selected)
        self.engine().addImageProvider("plot", self._provider)
        self.load_component("PlotFrame.qml", {
            "adapter": self._adapter, "theme": TOKENS, "frequencyNavigation": show_nav_buttons,
        })
        self._init_plot(panels)

    def set_frequency_navigation(self, frequencies, current_index, browsing):
        self._adapter.set_frequency_navigation(frequencies, current_index, browsing)

    def _frame_size(self):
        height = self.rootObject().property("plotHeight") if self.rootObject() else self.height()
        return max(480, self.width()), max(340, int(height))

    def showEvent(self, event):
        super().showEvent(event)
        self._request_draw()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.invalidate_background()

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, "_timer"):
            self._request_draw()
        return handled
