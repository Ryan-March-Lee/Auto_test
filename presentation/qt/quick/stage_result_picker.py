"""Qt Quick file chooser for explicit measurement-stage result selection."""

from PySide6.QtCore import QObject, QUrl, Signal, Slot

from .host import QuickHost


class StageResultPicker(QuickHost):
    selected = Signal(str)
    selection_cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.adapter = PickerAdapter(self)
        self.adapter.selected.connect(self.selected)
        self.adapter.selection_cancelled.connect(self.selection_cancelled)
        self.load_component("StageResultPicker.qml", {"adapter": self.adapter})

    def open(self, title, directory):
        root = self.rootObject()
        if root is not None:
            root.open(title, QUrl.fromLocalFile(str(directory)))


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
