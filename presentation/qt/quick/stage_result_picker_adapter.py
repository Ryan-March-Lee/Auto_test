"""QML protocol adapter for explicit measurement-stage result selection."""

from PySide6.QtCore import QObject, QUrl, Signal, Slot


class PickerAdapter(QObject):
    selected = Signal(str)
    selection_cancelled = Signal()
    requested = Signal(str, QUrl)

    def open(self, title, directory):
        self.requested.emit(title, QUrl.fromLocalFile(str(directory)))

    @Slot(QUrl)
    def selectedFile(self, url):
        self.selected.emit(url.toLocalFile())

    @Slot()
    def cancel(self):
        self.selection_cancelled.emit()
