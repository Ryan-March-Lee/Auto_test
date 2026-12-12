"""QML 模式徽标适配器：徽标文案与主题颜色，不依赖宿主控件。

本模块只承载与 ``WorkspaceStatus.qml`` 绑定的状态对象，不导入
``QuickHost``/``QWidget``；QWidget 宿主在 :mod:`presentation.qt.quick.workspace_status`，
由它加载 QML 并把本适配器注入。徽标文案仍由调用方经
:func:`presentation.qt.workspace_state.mode_text` 生成，不在本模块重写。
"""

from PySide6.QtCore import QObject, Property, Signal

from ..theme import TOKENS


class BadgeAdapter(QObject):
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
