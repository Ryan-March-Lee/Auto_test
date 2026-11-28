"""Modal Qt Quick forms for selecting or naming a configuration snapshot."""

from PySide6.QtCore import QObject, Property, Qt, Signal, Slot
from PySide6.QtWidgets import QDialog, QVBoxLayout

from ..configuration_snapshot_dialog import _format_saved_at
from ..theme import TOKENS
from .host import QuickHost


class _SnapshotDialog(QDialog):
    def _mount(self, component, binding):
        host = QuickHost(self)
        host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        host.load_component(component, {"form": binding, "theme": TOKENS})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(host)
        self.setFocusProxy(host)


class SnapshotList(QObject):
    changed = Signal()

    def __init__(self, repository, log, parent, *, choose, cancel, active):
        super().__init__(parent)
        self._repository = repository
        self._log = log
        self._choose = choose
        self._cancel = cancel
        self._active = active
        self._generation = 0
        self._snapshots = {}
        self._message = ""
        self.refresh()

    @Property("QVariantList", notify=changed)
    def entries(self):
        return [
            {"key": key, "name": snapshot.display_name,
             "savedAt": "项目内置模板" if snapshot.is_template else _format_saved_at(snapshot.saved_at)}
            for key, snapshot in self._snapshots.items()
        ]

    @Property(str, notify=changed)
    def message(self):
        return self._message

    @Slot()
    def refresh(self):
        self._generation += 1
        self._snapshots.clear()
        try:
            snapshots = tuple(self._repository.list())
        except (OSError, ValueError, RuntimeError) as error:
            self._message = "读取已保存配置失败，请刷新重试。"
            self._log(f"读取已保存配置失败: {error}")
        else:
            self._snapshots = {f"{self._generation}:{i}": item for i, item in enumerate(snapshots)}
            self._message = "" if snapshots else "还没有已保存的配置。"
        self.changed.emit()

    @Slot(str)
    def choose(self, key):
        snapshot = self._snapshots.get(key)
        if snapshot is not None and self._active():
            self._choose(snapshot)

    @Slot()
    def cancel(self):
        self._cancel()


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


class SnapshotName(QObject):
    def __init__(self, parent, *, submit, cancel, active):
        super().__init__(parent)
        self._submit = submit
        self._cancel = cancel
        self._active = active

    @Slot(str)
    def submit(self, value):
        if self._active():
            self._submit(value)

    @Slot()
    def cancel(self):
        self._cancel()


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
