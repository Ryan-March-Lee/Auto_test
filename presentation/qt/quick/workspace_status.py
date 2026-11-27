"""QML mode badge for the persistent measurement workspace."""

from PySide6.QtCore import QObject, Property, Signal

from .host import QuickHost
from ..theme import TOKENS


class WorkspaceStatusBadge(QuickHost):
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.adapter = _BadgeAdapter(self, text)
        self.load_component("WorkspaceStatus.qml", {"adapter": self.adapter})
        self.setFixedHeight(36)

    def setText(self, text): self.adapter.set_text(text)
    def text(self): return self.adapter._text


class _BadgeAdapter(QObject):
    changed = Signal()

    def __init__(self, parent, text):
        super().__init__(parent)
        self._text = text

    @Property(str, notify=changed)
    def text(self): return self._text

    @Property(str, constant=True)
    def backgroundColor(self): return TOKENS["primary_soft"]

    @Property(str, constant=True)
    def borderColor(self): return TOKENS["primary_soft_border"]

    @Property(str, constant=True)
    def textColor(self): return TOKENS["primary_pressed"]

    def set_text(self, text):
        if text != self._text:
            self._text = text
            self.changed.emit()
