"""Modal Qt Quick forms for selecting or naming a configuration snapshot.

The list/name state adapters live in :mod:`presentation.qt.quick.snapshot_adapters`;
this module only keeps the QDialog hosts and the QML mounting.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QVBoxLayout

from ..theme import TOKENS
from .host import QuickHost
from .snapshot_adapters import SnapshotList, SnapshotName


class _SnapshotDialog(QDialog):
    def _mount(self, component, binding):
        host = QuickHost(self)
        host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        host.load_component(component, {"form": binding, "theme": TOKENS})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(host)
        self.setFocusProxy(host)


class SnapshotPicker(_SnapshotDialog):
    def __init__(self, repository, log, parent):
        super().__init__(parent)
        self.selected_snapshot = None
        self.setWindowTitle("加载配置")
        self.setMinimumSize(360, 260)
        self.resize(560, 400)
        self._mount("ConfigurationSnapshotPicker.qml", SnapshotList(
            repository, log, self, choose=self._accept_snapshot, cancel=self.reject, active=self.isVisible,
        ))

    def _accept_snapshot(self, snapshot):
        self.selected_snapshot = snapshot
        self.accept()


def request_name(parent):
    dialog = _SnapshotDialog(parent)
    dialog.setWindowTitle("保存配置")
    dialog.setMinimumSize(320, 130)
    dialog.resize(440, 130)
    names = []

    def accept(value):
        names.append(value)
        dialog.accept()

    binding = SnapshotName(dialog, submit=accept, cancel=dialog.reject, active=dialog.isVisible)
    dialog._mount("ConfigurationSnapshotName.qml", binding)
    accepted = dialog.exec() == QDialog.DialogCode.Accepted
    name = names[0] if names else ""
    dialog.deleteLater()
    return name, accepted
