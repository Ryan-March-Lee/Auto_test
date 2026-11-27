"""Local QML loading and diagnostics for embedded Qt Quick components."""

import logging
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtQuickWidgets import QQuickWidget

_LOGGER = logging.getLogger(__name__)
_QML_DIR = Path(__file__).resolve().parent


class QuickHost(QQuickWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setResizeMode(QQuickWidget.ResizeMode.SizeRootObjectToView)
        self.statusChanged.connect(self._report_load_error)

    def load_component(self, source: str | Path, initial_properties: dict) -> None:
        self.setInitialProperties(initial_properties)
        self.setSource(QUrl.fromLocalFile(str(_QML_DIR / source)))

    def _report_load_error(self, status: QQuickWidget.Status) -> None:
        if status != QQuickWidget.Status.Error:
            return
        for error in self.errors():
            _LOGGER.error("QML: %s", error.toString())
