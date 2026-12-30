"""Present a cached Agg frame in Qt Quick, without a hidden QWidget canvas."""

import logging

from matplotlib.backends.backend_agg import FigureCanvasAgg
from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider

from ..plot_figure import PlotFigure
from .agg_frame import agg_image

logger = logging.getLogger(__name__)


class FrameProvider(QQuickImageProvider):
    def __init__(self):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self.frame = QImage()

    def requestImage(self, _id, size, _requested_size):
        frame = self.frame
        if size is not None:
            size.setWidth(frame.width())
            size.setHeight(frame.height())
        return frame


class _PlotAdapter(QObject):
    changed = Signal()
    frequencies_changed = Signal()
    selection_changed = Signal()
    zoom_requested = Signal(int)
    previous_requested = Signal()
    next_requested = Signal()
    follow_latest_requested = Signal()
    frequency_selected = Signal(float)

    def __init__(self, parent, provider_name):
        super().__init__(parent)
        self._provider_name = provider_name
        self.revision = 0
        self.zoom_level = 0
        self.wheel_zoomed = False
        self.has_data = False
        self._frequency_navigation = ((), -1, False)

    @Property(str, notify=changed)
    def source(self):
        return f"image://{self._provider_name}/frame-{self.revision}" if self.revision else ""

    @Property(bool, notify=changed)
    def canZoom(self):
        return self.has_data and self.zoom_level < 6

    @Property(bool, notify=changed)
    def canReset(self):
        return self.zoom_level > 0 or self.wheel_zoomed

    @Slot(int)
    def zoom(self, delta):
        self.zoom_requested.emit(delta)

    frequencies = Property("QVariantList", lambda self: list(self._frequency_navigation[0]), notify=frequencies_changed)
    frequencyIndex = Property(int, lambda self: self._frequency_navigation[1], notify=selection_changed)
    frequencyBrowsing = Property(bool, lambda self: self._frequency_navigation[2], notify=selection_changed)

    def set_frequency_navigation(self, frequencies, current_index, browsing):
        values = tuple(frequencies)
        state = (values, current_index if values else -1, browsing)
        previous = self._frequency_navigation
        self._frequency_navigation = state
        if values != previous[0]:
            self.frequencies_changed.emit()
        if state[1:] != previous[1:]:
            self.selection_changed.emit()

    @Slot()
    def previousFrequency(self):
        self.previous_requested.emit()

    @Slot()
    def nextFrequency(self):
        self.next_requested.emit()

    @Slot()
    def followLatest(self):
        self.follow_latest_requested.emit()

    @Slot(float)
    def selectFrequency(self, frequency):
        self.frequency_selected.emit(frequency)


class _AggPlot(PlotFigure):
    """Frame scheduling and projection shared by both Qt Quick hosts."""

    DRAW_INTERVAL_MS = 100

    def _setup_frame(self, provider_name, draw_interval_ms):
        self._provider = FrameProvider()
        self._adapter = _PlotAdapter(self, provider_name)
        self._adapter.zoom_requested.connect(self._zoom)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(draw_interval_ms)
        self._timer.timeout.connect(self.flush_pending)
        self._pending_record = None
        self._frame_failed = False
        self._wheel_views = {}

    def _create_canvas(self, figure):
        return FigureCanvasAgg(figure)

    def _mount_canvas(self, canvas):
        pass

    def _discard_canvas(self):
        self._pending_record = None
        self._reset_zoom()

    def invalidate_background(self):
        self._static_dirty = True
        self._request_draw()

    def update_plot(self, data):
        self.update_plot_snapshot(lambda: data)

    def update_plot_snapshot(self, snapshot):
        # The page owns complete data. Project it only when a frame will be drawn.
        self._pending_record = snapshot
        self._request_draw()

    def clear_plots(self):
        self._pending_record = None
        self._reset_zoom()
        super().clear_plots()

    def _reset_zoom(self):
        self._adapter.zoom_level = 0
        self._adapter.wheel_zoomed = False
        self._wheel_views.clear()

    def _request_draw(self):
        if self.isVisible() and not self._timer.isActive() and self._needs_frame():
            self._timer.start()

    def _needs_frame(self):
        return (
            self._pending_record is not None
            or self._frame_failed
            or not self._background_valid()
            or self.figure.dpi != 100 * self.devicePixelRatioF()
        )

    def flush_pending(self):
        if not self.isVisible() or not self._needs_frame():
            return
        snapshot = self._pending_record
        try:
            if snapshot is not None:
                super().update_plot(snapshot())
                if not any(panel.has_data for panel in self._panels):
                    self._reset_zoom()
                self._apply_zoom()
            self._publish_frame()
        except (ArithmeticError, AttributeError, MemoryError, OSError, RuntimeError, TypeError, ValueError):
            self._frame_failed = True
            self._static_dirty = True
            logger.exception("无法刷新 QML 图表，保留上一次成功的画面")
        else:
            self._frame_failed = False
            self._pending_record = None
        finally:
            self._timer.stop()

    def _publish_frame(self):
        width, height = self._frame_size()
        dpi = 100 * self.devicePixelRatioF()
        if not self._background_valid() or self.figure.dpi != dpi:
            self.figure.set_dpi(dpi)
            self.figure.set_size_inches(width / 100, height / 100)
            self._rebuild_frame()
        self._draw_dynamic()
        frame = agg_image(self.canvas)
        if frame.isNull():
            raise RuntimeError("图表帧为空")
        self._provider.frame = frame
        self._adapter.revision += 1
        self._adapter.has_data = any(panel.has_data for panel in self._panels)
        self._adapter.changed.emit()

    def _zoom(self, delta):
        if not self._adapter.has_data:
            return
        level = max(0, min(6, self._adapter.zoom_level + delta)) if delta else 0
        if level != self._adapter.zoom_level or (not delta and self._wheel_views):
            if not delta:
                self._reset_zoom()
            self._adapter.zoom_level = level
            self._apply_zoom()
            self.invalidate_background()

    def _apply_zoom(self):
        scale = 0.8 ** self._adapter.zoom_level
        for panel in self._panels:
            if not panel.has_data:
                self._wheel_views.pop(panel.spec.key, None)
            wheel_view = self._wheel_views.get(panel.spec.key)
            for index, (bounds, setter, getter) in enumerate((
                (panel.xlim, panel.axis.set_xlim, panel.axis.get_xlim),
                (panel.ylim, panel.axis.set_ylim, panel.axis.get_ylim),
            ), start=1):
                low, high = bounds
                trim = (high - low) * (1 - scale) / 2 if panel.has_data else 0
                limits = wheel_view[index] if wheel_view else (low + trim, high - trim)
                if getter() != limits:
                    setter(*limits)
                    self._static_dirty = True
            self._place_annotation(panel)
        self._adapter.wheel_zoomed = bool(self._wheel_views)

    def _panel_at(self, x, y):
        frame = self._provider.frame
        if not self.isVisible() or frame.isNull() or not (0 <= x <= 1 and 0 <= y <= 1):
            return None
        px, py = x * frame.width(), (1 - y) * frame.height()
        return next(((panel, px, py) for panel in self._panels
                     if panel.has_data and panel.axis.bbox.contains(px, py)), None)

    def _zoom_at(self, x, y, delta):
        hit = self._panel_at(x, y)
        if hit is None or not delta:
            return False
        panel, px, py = hit
        key = panel.spec.key
        level = self._wheel_views.get(key, (0,))[0]
        new_level = max(0, min(6, level + (1 if delta > 0 else -1)))
        if new_level == level:
            return True
        if new_level == 0:
            self._wheel_views.pop(key, None)
        else:
            cx, cy = panel.axis.transData.inverted().transform((px, py))
            scale = 0.8 ** (new_level - level)
            xlim = tuple(cx + (limit - cx) * scale for limit in panel.axis.get_xlim())
            ylim = tuple(cy + (limit - cy) * scale for limit in panel.axis.get_ylim())
            self._wheel_views[key] = new_level, xlim, ylim
        self._apply_zoom()
        self.invalidate_background()
        return True

    def _point_at(self, x, y, radius_x, radius_y):
        hit = self._panel_at(x, y)
        if hit is None or radius_x <= 0 or radius_y <= 0:
            return ""
        panel, px, py = hit
        frame = self._provider.frame
        rx, ry = radius_x * frame.width(), radius_y * frame.height()
        traces = list(panel.reference_lines.items())
        if panel.line.get_visible() and panel.selected_frequency is not None:
            traces.insert(0, (panel.selected_frequency, panel.line))
        nearest = None
        best_distance = 1.0
        for frequency, line in traces:
            points = line.get_xydata()
            display = panel.axis.transData.transform(points)
            for (vx, vy), (dx, dy) in zip(points, display):
                distance = ((dx - px) / rx) ** 2 + ((dy - py) / ry) ** 2
                if distance < best_distance and panel.axis.bbox.contains(dx, dy):
                    nearest = frequency, vx, vy
                    best_distance = distance
        if nearest is None:
            return ""
        frequency, vx, vy = nearest
        axis = panel.axis
        return (f"{frequency:g} GHz\n{axis.get_xlabel()}  {vx:.3f}"
                f"\n{axis.get_ylabel()}  {vy:.3f}")


class QuickPlot(QObject, _AggPlot):
    """One plot projection whose provider belongs to the independent QML engine."""

    def __init__(self, name, parent=None, panels=None, *, draw_interval_ms=_AggPlot.DRAW_INTERVAL_MS):
        super().__init__(parent)
        self._provider_name = f"plot-{name}"
        self._size = (480, 340)
        self._pixel_ratio = 1.0
        self._visible = False
        self._setup_frame(self._provider_name, draw_interval_ms)
        self._init_plot(panels)

    adapter = Property(QObject, lambda self: self._adapter, constant=True)

    def register_provider(self, engine):
        if engine.imageProvider(self._provider_name) is not None:
            raise ValueError(f"图表提供器名称重复：{self._provider_name}")
        engine.addImageProvider(self._provider_name, self._provider)

    def isVisible(self):
        return self._visible

    def devicePixelRatioF(self):
        return self._pixel_ratio

    def _frame_size(self):
        return self._size

    @Slot(float, float, int, result=bool)
    def zoomAt(self, x, y, delta):
        return self._zoom_at(x, y, delta)

    @Slot(float, float, float, float, result=str)
    def pointAt(self, x, y, radius_x, radius_y):
        return self._point_at(x, y, radius_x, radius_y)

    @Slot(bool, float, float, float)
    def setViewport(self, visible, width, height, ratio):
        size = max(480, round(width)), max(340, round(height))
        if size != self._size or ratio != self._pixel_ratio:
            self._size = size
            self._pixel_ratio = ratio
            self._static_dirty = True
        self._visible = visible
        if visible:
            self._request_draw()
        else:
            self._timer.stop()
