"""QuickHost：把 QML 组件装进 Widgets 页面的宿主，并统一注入主题。

两套入口（完整 Widgets 窗口与独立 QML 窗口）都要看到同一份颜色、字号与圆角。主题因此
不在这里手写：:func:`presentation.qt.quick.theme.quick_theme` 把 ``theme.TOKENS`` 与
样式表里的字号、圆角、动效时长换算成 QML 能直接用的数值，宿主把它作为 ``theme``
注入。组件只写 ``theme.primary`` / ``theme.fontBody``，不再各写字号。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtQuickWidgets import QQuickWidget

from .theme import quick_theme

_LOGGER = logging.getLogger(__name__)
_QML_DIR = Path(__file__).resolve().parent


class QuickHost(QQuickWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setResizeMode(QQuickWidget.ResizeMode.SizeRootObjectToView)
        self._destroyed = False
        self.statusChanged.connect(self._report_load_error)

    @property
    def is_destroyed(self):
        """请求销毁状态；不覆盖 QObject.destroyed 原生信号。"""
        return self._destroyed

    def destroy(self) -> None:
        """卸载组件并安排销毁宿主；重复调用不会触碰已销毁的 C++ 对象。"""
        if self._destroyed:
            return
        self._destroyed = True
        self.setSource(QUrl())
        self.deleteLater()

    def load_component(self, source: str | Path, initial_properties: dict) -> None:
        """加载组件；调用方没给 ``theme`` 时注入统一主题。

        阶段条等组件自带更细的主题（字体对象、动效时长），它们显式传入 ``theme``，
        这里不能覆盖：覆盖会让 ``theme.titleFont`` 之类的键消失。

        欢迎页的 ``ModeButtonPainted`` 来自 ``ParityButton`` 模块，必须在引擎里先注册，
        因此加载任何组件之前都走一次 :func:`register_mode_button_type`。
        """
        if self._destroyed:
            raise RuntimeError("QuickHost 已销毁，不能再次加载组件")
        from .qml_types import (
            register_action_type,
            register_card_types,
            register_mode_button_type,
        )

        register_mode_button_type()
        register_card_types()
        register_action_type()
        properties = dict(initial_properties)
        properties.setdefault("theme", quick_theme())
        self.setInitialProperties(properties)
        self.setSource(QUrl.fromLocalFile(str(_QML_DIR / source)))

    def _report_load_error(self, status: QQuickWidget.Status) -> None:
        if status != QQuickWidget.Status.Error:
            return
        for error in self.errors():
            _LOGGER.error("QML: %s", error.toString())
