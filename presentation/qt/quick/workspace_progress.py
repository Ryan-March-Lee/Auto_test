"""QML progress hairline preserving the workspace's existing API."""

from .host import QuickHost
from .workspace_progress_adapter import ProgressAdapter


class MeasurementProgressHairline(QuickHost):
    HEIGHT = 2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("measurementProgressHairlineHost")
        self.setFixedHeight(self.HEIGHT)
        self.adapter = ProgressAdapter(self)
        self.load_component("WorkspaceProgress.qml", {"adapter": self.adapter})

    def value(self): return self.adapter._value
    def is_active(self): return self.adapter._active
    def fill_width(self): return round(self.width() * self.adapter._value / 100) if self.adapter._active else 0

    def set_value(self, value):
        self.adapter.set_value(value)

    def set_active(self, active):
        if not isinstance(active, bool):
            raise TypeError("active 必须是 bool")
        self.adapter.set_active(active)
