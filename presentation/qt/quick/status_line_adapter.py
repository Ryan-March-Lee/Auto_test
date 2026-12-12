"""Shared single-line status state used by the QWidget and QML status lines.

纯状态对象：最近一条状态文本、消息列表与 tooltip 历史都由这里维护；本模块不导入
``QFrame``、``QuickHost`` 或任一宿主控件，QWidget 宿主只负责装载 QML 并注入实例。
"""

from html import escape

from PySide6.QtCore import QObject, Property, Signal

from ..theme import TOKENS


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
