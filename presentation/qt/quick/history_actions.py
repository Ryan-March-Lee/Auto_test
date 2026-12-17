"""Qt Quick history controls bound to the Quick history session actions."""

from PySide6.QtCore import QObject, Property, QRect, Signal, Slot
from PySide6.QtQuick import QQuickItem

from ..theme import TOKENS
from .host import QuickHost


class QuickHistoryActions(QuickHost):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.adapter = _HistoryActionsAdapter(self)
        self.load_component("HistoryActions.qml", {"adapter": self.adapter})
        self._items = {
            name: self.rootObject().findChild(QQuickItem, name)
            for name in ("loadHistory", "openReport", "saveAs", "previousFrequency", "frequencyLabel", "nextFrequency")
        }
        root = self.rootObject()
        if root is not None:
            root.implicitHeightChanged.connect(self._sync_height)
            self._sync_height()

    def action_proxy(self, name):
        return _QuickItemProxy(self, self._items[name])

    def _sync_height(self):
        self.setFixedHeight(round(self.rootObject().implicitHeight()))


class _HistoryActionsAdapter(QObject):
    changed = Signal()
    action_requested = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self._loaded = False
        self._report_enabled = False
        self._save_enabled = False
        self._previous = False
        self._next = False
        self._frequency = "未加载数据"
        self._frequency_override = None
        self._report_hint = "请先加载一条历史结果"

    @Property(bool, notify=changed)
    def canOpenReport(self): return self._report_enabled

    @Property(bool, notify=changed)
    def canSave(self): return self._save_enabled

    @Property(bool, notify=changed)
    def hasPrevious(self): return self._previous

    @Property(bool, notify=changed)
    def hasNext(self): return self._next

    @Property(str, notify=changed)
    def frequencyText(self): return self._frequency

    @Property(str, notify=changed)
    def reportHint(self): return self._report_hint

    @Property(str, constant=True)
    def borderColor(self): return TOKENS["border"]

    @Property(str, constant=True)
    def secondaryText(self): return TOKENS["text_secondary"]

    def publish(self, *, loaded, report_available, previous, next_, frequency):
        self._loaded = loaded
        self._report_enabled = report_available
        self._save_enabled = loaded
        self._previous, self._next = previous, next_
        if self._frequency_override is None:
            self._frequency = frequency
        self.changed.emit()

    @Slot(str)
    def request(self, action): self.action_requested.emit(action)


class _QuickItemProxy:
    def __init__(self, host, item):
        self.host = host
        self.item = item

    def text(self): return self.item.property("text")

    def setText(self, value):
        if self.item.objectName() == "frequencyLabel":
            self.host.adapter._frequency_override = value
            self.host.adapter._frequency = value
            self.host.adapter.changed.emit()

    def isEnabled(self): return self.item.isEnabled()

    def setEnabled(self, enabled):
        if self.item.objectName() == "openReport":
            self.host.adapter._report_enabled = enabled
        elif self.item.objectName() == "saveAs":
            self.host.adapter._save_enabled = enabled
        self.host.adapter.changed.emit()

    def toolTip(self): return self.item.property("ToolTip.text")
    def setToolTip(self, value):
        if self.item.objectName() == "openReport":
            self.host.adapter._report_hint = value
            self.host.adapter.changed.emit()
        else:
            self.item.setProperty("ToolTip.text", value)
    def toolTip(self):
        if self.item.objectName() == "openReport":
            return self.host.adapter._report_hint
        if self.item.objectName() == "previousFrequency":
            return "上一个频点"
        if self.item.objectName() == "nextFrequency":
            return "下一个频点"
        return self.item.property("Accessible.name")

    def click(self):
        actions = {
            "loadHistory": "load", "openReport": "report",
            "previousFrequency": "previous", "nextFrequency": "next",
        }
        action = actions.get(self.item.objectName())
        if action is not None:
            self.host.adapter.request(action)

    def geometry(self):
        point = self.item.mapToItem(None, 0, 0)
        return QRect(round(point.x()), round(point.y()), round(self.item.width()), round(self.item.height()))

    def minimumWidth(self):
        return 88 if self.item.objectName() == "frequencyLabel" else 0
