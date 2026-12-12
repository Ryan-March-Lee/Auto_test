"""Single-line shared status display backed by the window's Python history.

状态对象在 :mod:`presentation.qt.quick.status_line_adapter`；本模块只保留 QWidget 宿主
与兼容代理，负责装载 ``StatusLine.qml`` 并注入适配器。
"""

from PySide6.QtWidgets import QFrame, QSizePolicy, QVBoxLayout

from .host import QuickHost
from .status_line_adapter import StatusAdapter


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
