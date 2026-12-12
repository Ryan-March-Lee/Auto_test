"""QML mode badge QWidget host for the persistent measurement workspace.

徽标状态对象在 :mod:`presentation.qt.quick.workspace_status_adapter`；本模块只做
``QuickHost`` 装配，加载 QML 并把适配器注入。
"""

from .host import QuickHost
from .workspace_status_adapter import BadgeAdapter


class WorkspaceStatusBadge(QuickHost):
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.adapter = BadgeAdapter(self, text)
        self.load_component("WorkspaceStatus.qml", {"adapter": self.adapter})
        self.setFixedHeight(36)

    def setText(self, text): self.adapter.set_text(text)
    def text(self): return self.adapter._text
