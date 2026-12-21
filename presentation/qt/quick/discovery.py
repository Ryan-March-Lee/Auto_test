"""Discovery controls and a model keyed by scan generation and device identity."""

from PySide6.QtCore import QAbstractListModel, QModelIndex, Property, Qt, Signal

from ..discovery_model import SCAN_MODE_CHOICES


class DeviceListModel(QAbstractListModel):
    changed = Signal()
    _roles = (
        "key", "code", "description", "address", "status", "detail", "picture",
        "selectable", "selected",
        "registrable", "modelSupportStatus", "modelSupportReason", "modelSupportText",
    )

    def __init__(self, parent):
        super().__init__(parent)
        self._rows = []

    def roleNames(self):
        return {Qt.ItemDataRole.UserRole + i: name.encode() for i, name in enumerate(self._roles)}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index, role):
        offset = role - Qt.ItemDataRole.UserRole
        if index.isValid() and 0 <= index.row() < len(self._rows) and 0 <= offset < len(self._roles):
            return self._rows[index.row()][offset]
        return None

    def replace_rows(self, rows):
        if [row[0] for row in rows] != [row[0] for row in self._rows]:
            self.beginResetModel()
            self._rows = rows
            self.endResetModel()
        else:
            for index, (old, new) in enumerate(zip(self._rows, rows)):
                if old != new:
                    self._rows[index] = new
                    item = self.index(index, 0)
                    self.dataChanged.emit(item, item)
        self.changed.emit()

    @Property("QStringList", constant=True)
    def modes(self):
        return [label for _mode, label in SCAN_MODE_CHOICES]

    @Property("QVariantMap", notify=changed)
    def state(self):
        return self.discovery_state()

