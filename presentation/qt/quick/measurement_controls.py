"""Qt Quick measurement controls host backed by the shared action adapter."""

from PySide6.QtCore import QRect
from PySide6.QtQuick import QQuickItem

from ..theme import TOKENS
from .host import QuickHost
from .measurement_controls_adapter import ControlAdapter


class QuickMeasurementControls(QuickHost):
    def __init__(self, parent, *, labels=None):
        super().__init__(parent)
        self.adapter = ControlAdapter(self, labels or {})
        self.load_component("MeasurementControls.qml", {"adapter": self.adapter, "theme": TOKENS})
        root = self.rootObject()
        if root is not None:
            root.implicitHeightChanged.connect(self._sync_height)
            self._sync_height()

    def action_button(self, name):
        name = {
            "startMeasurement": "startCableLoss",
            "stopMeasurement": "stopCableLoss",
            "loadMeasurementData": "loadCableLoss",
            "viewConnectionDiagram": "viewCableDiagram",
        }.get(name, name)
        item = self.rootObject().findChild(QQuickItem, name)
        return _QuickActionProxy(self, item)

    def _sync_height(self):
        self.setFixedHeight(round(self.rootObject().implicitHeight()))


class _QuickActionProxy:
    def __init__(self, host, item):
        self.host, self.item = host, item

    def click(self):
        action = {
            "startCableLoss": "start", "stopCableLoss": "stop",
            "loadCableLoss": "load", "viewCableDiagram": "diagram",
        }[self.item.objectName()]
        self.host.adapter.request(action)

    def isEnabled(self): return self.item.isEnabled()
    def isHidden(self): return not self.item.isVisible()
    def text(self): return self.item.property("text")
    def property(self, name):
        if name == "variant":
            return "primary" if self.item.property("highlighted") else "secondary"
        return self.item.property(name)
    def setToolTip(self, value): self.host.setToolTip(value)
    def toolTip(self): return self.host.toolTip()
    def parentWidget(self): return self.host.parentWidget()
    def geometry(self):
        point = self.item.mapToItem(None, 0, 0)
        return QRect(round(point.x()), round(point.y()), round(self.item.width()), round(self.item.height()))
