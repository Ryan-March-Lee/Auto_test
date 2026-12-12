"""Qt Quick file chooser host for explicit measurement-stage result selection."""

from PySide6.QtCore import QUrl, Signal

from .host import QuickHost
from .stage_result_picker_adapter import PickerAdapter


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
