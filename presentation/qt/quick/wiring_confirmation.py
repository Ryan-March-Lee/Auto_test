"""Non-blocking wiring confirmation with a native modal window and QML content."""

from matplotlib.backends.backend_agg import FigureCanvasAgg
from PySide6.QtCore import QObject, Property, Slot
from PySide6.QtWidgets import QDialog, QVBoxLayout

from ..connection_dialog import build_diagram
from ..theme import TOKENS
from .host import QuickHost
from .plot import FrameProvider, agg_image


def render_wiring(diagram_type):
    figure, reason = build_diagram(diagram_type)
    frame = None
    if reason is None:
        try:
            canvas = FigureCanvasAgg(figure)
            canvas.draw()
            frame = agg_image(canvas)
            if frame.isNull():
                reason = "连接图渲染失败：图像为空"
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            reason = f"连接图渲染失败: {error}"
    return figure, frame, reason


class WiringConfirmation(QDialog):
    def __init__(self, diagram_type, parent):
        super().__init__(parent)
        self.setWindowTitle("确认线损路径 1 接线" if diagram_type == "cable_loss_path1" else "确认线损路径 2 接线")
        self.setModal(True)
        host = QuickHost(self)
        provider = FrameProvider()
        figure, frame, reason = render_wiring(diagram_type)
        if frame is not None:
            provider.frame = frame
        host.engine().addImageProvider("wiring", provider)
        adapter = _WiringAdapter(self, reason)
        self._adapter = adapter
        host.load_component("WiringConfirmation.qml", {"adapter": adapter, "theme": TOKENS})
        if host.rootObject() is None:
            raise RuntimeError("无法加载接线确认界面")
        layout = QVBoxLayout(self)
        layout.addWidget(host)
        ratio = figure.get_figheight() / figure.get_figwidth()
        self.resize(920, max(280, min(640, round(920 * ratio) + 78)))

    def done(self, result):
        if result != QDialog.Accepted or self._adapter.image_ready:
            super().done(result)


class _WiringAdapter(QObject):
    def __init__(self, dialog, reason):
        super().__init__(dialog)
        self._reason = reason
        self.image_ready = False

    @Property(bool, constant=True)
    def available(self):
        return self._reason is None

    @Property(str, constant=True)
    def reason(self):
        return self._reason or ""

    @Property(str, constant=True)
    def source(self):
        return "image://wiring/diagram" if self.available else ""

    @Slot(bool)
    def setImageReady(self, ready):
        self.image_ready = self.available and ready

    @Slot(bool)
    def finish(self, accepted):
        if accepted:
            self.parent().accept()
        else:
            self.parent().reject()
