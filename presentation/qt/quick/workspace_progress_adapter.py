"""QML 进度适配器：进度数值与活动状态，不依赖宿主控件。

本模块只承载与 ``WorkspaceProgress.qml`` 绑定的状态对象，不导入任何 Qt 控件宿主；
独立 QML 工作台把本适配器注入进度组件。
"""

import math

from PySide6.QtCore import QObject, Property, Signal

from ..theme import TOKENS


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
