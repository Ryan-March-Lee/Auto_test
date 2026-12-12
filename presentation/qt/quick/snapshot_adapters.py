"""纯快照适配器：已保存配置的列表与命名输入绑定。

Widgets 快照对话框（``snapshot.py`` 的 ``SnapshotPicker``）与独立 QML 窗口共用这份
状态适配；它只依赖 ``QtCore`` 的 QObject/Property/Signal/Slot 与 A2 的
``format_saved_at()``，不加载 QDialog、QWidget 或 ``QuickHost``。
"""

from PySide6.QtCore import QObject, Property, Signal, Slot

from ..snapshot_display import format_saved_at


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
             "savedAt": "项目内置模板" if snapshot.is_template else format_saved_at(snapshot.saved_at)}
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
