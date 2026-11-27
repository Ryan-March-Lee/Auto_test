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
        self.messages_list = []
        self.adapter = _StatusAdapter(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        self.host = QuickHost(self)
        self.host.setFixedHeight(24)
        self.host.load_component("StatusLine.qml", {"adapter": self.adapter})
        layout.addWidget(self.host)
        self.status_line = _StatusProxy(self.adapter)
        self.add_log_message("", initial=True)

    def add_log_message(self, message, *, initial=False):
        if not initial:
            self.messages_list.append(str(message))
            self.messages_list = self.messages_list[-200:]
        text = str(message)
        self.adapter.publish(
            text=("暂无状态" if initial else " ".join(text.split()) or "—"),
            history=self._tooltip(),
        )

    def _tooltip(self):
        blocks = [
            escape(message.replace("\r\n", "\n").replace("\r", "\n")).replace("\n", "<br>")
            for message in self.messages_list[-6:] if message.strip()
        ]
        return f"<qt>{'<br><br>'.join(blocks)}</qt>" if blocks else ""

    def messages(self): return tuple(self.messages_list)
    def latest_message(self): return self.messages_list[-1] if self.messages_list else None
    def status_text(self): return self.adapter._text

    def clear_log(self):
        self.messages_list.clear()
        self.adapter.publish(text="暂无状态", history="")

    def update_status(self): pass


class _StatusAdapter(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._text = "暂无状态"
        self._history = ""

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
