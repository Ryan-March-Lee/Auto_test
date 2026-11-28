"""QML progress hairline preserving the workspace's existing API."""

import math

from PySide6.QtCore import QObject, Property, Signal
from PySide6.QtWidgets import QWidget

from ..theme import TOKENS
from .host import QuickHost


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


class ProgressAdapter(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._value = 0
        self._active = False

    @Property(bool, notify=changed)
    def active(self): return self._active

    @Property(int, notify=changed)
    def progress(self): return self._value

    @Property(str, constant=True)
    def track(self): return TOKENS["border"]

    @Property(str, constant=True)
    def fill(self): return TOKENS["primary"]

    def set_value(self, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("进度必须是整数或浮点数")
        if not math.isfinite(float(value)):
            raise ValueError("进度必须是有限数值")
        clamped = max(0, min(100, round(value)))
        if self._active and clamped != self._value:
            self._value = clamped
            self.changed.emit()

    def set_active(self, active):
        if active != self._active:
            self._active = active
            self._value = 0
            self.changed.emit()
