"""Test-only Qt Quick widget mount shared by QML component tests.

Production no longer ships a Widgets-based QML host; only the independent QML
window is supported. Component-level tests still need a small offscreen
container to load individual QML files, so this fixture provides that minimal
service without being part of the presentation package.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtQuickWidgets import QQuickWidget

from presentation.qt.quick.theme import quick_theme

_LOGGER = logging.getLogger(__name__)
_QML_DIR = Path(__file__).resolve().parents[2] / "presentation" / "qt" / "quick"


class QmlTestHost(QQuickWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setResizeMode(QQuickWidget.ResizeMode.SizeRootObjectToView)
        self._destroyed = False
        self.statusChanged.connect(self._report_load_error)

    @property
    def is_destroyed(self):
        return self._destroyed

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self.setSource(QUrl())
        self.deleteLater()

    def load_component(self, source: str | Path, initial_properties: dict) -> None:
        if self._destroyed:
            raise RuntimeError("QmlTestHost 已销毁，不能再次加载组件")
        from presentation.qt.quick.qml_types import (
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
