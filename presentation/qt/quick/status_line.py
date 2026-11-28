"""Single-line shared status display backed by the window's Python history."""

from html import escape

from PySide6.QtCore import QObject, Property, Signal
from PySide6.QtWidgets import QFrame, QSizePolicy, QVBoxLayout

from .host import QuickHost
from ..theme import TOKENS


class StatusPanel(QFrame):
    MINIMUM_WIDTH = 260

    def __init__(self, *, parent=None):
        super().__init__(parent)
        self.setObjectName("statusPanel")
        self.setMinimumWidth(self.MINIMUM_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.adapter = StatusAdapter(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        self.host = QuickHost(self)
        self.host.setFixedHeight(24)
        self.host.load_component("StatusLine.qml", {"adapter": self.adapter})
        layout.addWidget(self.host)
        self.status_line = _StatusProxy(self.adapter)
        self.add_log_message("", initial=True)

    def add_log_message(self, message, *, initial=False):
        self.adapter.add_log_message(message, initial=initial)

    @property
    def messages_list(self):
        return self.adapter.messages_list

    def messages(self): return tuple(self.messages_list)
    def latest_message(self): return self.messages_list[-1] if self.messages_list else None
    def status_text(self): return self.adapter._text

    def clear_log(self):
        self.adapter.clear_log()

    def update_status(self): pass


class StatusAdapter(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._text = "暂无状态"
        self._history = ""
        self.messages_list = []

    def add_log_message(self, message, *, initial=False):
        text = str(message)
        if not initial:
            self.messages_list.append(text)
            del self.messages_list[:-200]
        blocks = [
            escape(entry.replace("\r\n", "\n").replace("\r", "\n")).replace("\n", "<br>")
            for entry in self.messages_list[-6:] if entry.strip()
        ]
        self.publish(
            text=("暂无状态" if initial else " ".join(text.split()) or "—"),
            history=f"<qt>{'<br><br>'.join(blocks)}</qt>" if blocks else "",
        )

    def clear_log(self):
        self.messages_list.clear()
        self.publish(text="暂无状态", history="")

    @Property(str, notify=changed)
    def text(self): return self._text

    @Property(str, notify=changed)
    def history(self): return self._history

    @Property(str, constant=True)
    def secondaryText(self): return TOKENS["text_secondary"]

    @Property(str, constant=True)
    def textColor(self): return TOKENS["text"]

    def publish(self, *, text, history):
        self._text, self._history = text, history
        self.changed.emit()


class _StatusProxy:
    def __init__(self, adapter): self.adapter = adapter
    def full_text(self): return self.adapter._text
    def text(self): return self.adapter._text
    def set_full_text(self, text):
        self.adapter.publish(text=str(text), history=self.adapter._history)
    def setText(self, text): self.set_full_text(text)
    def toolTip(self): return self.adapter._history
    def setToolTip(self, tooltip):
        self.adapter.publish(text=self.adapter._text, history=str(tooltip))
