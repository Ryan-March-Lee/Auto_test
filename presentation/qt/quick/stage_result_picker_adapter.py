"""QML protocol adapter for the unified load selector and file picker."""

from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot


class PickerAdapter(QObject):
    selected = Signal(str)
    selection_cancelled = Signal()
    requested = Signal(str, QUrl)
    optionSelected = Signal(str)
    unfinishedSelected = Signal(str)
    selectorChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._selector_open = False
        self._selector_title = ""
        self._selector_options: list[dict] = []
        self._selector_unfinished: list[dict] = []

    selectorOpen = Property(bool, lambda self: self._selector_open, notify=selectorChanged)
    selectorTitle = Property(str, lambda self: self._selector_title, notify=selectorChanged)
    selectorOptions = Property(
        "QVariantList", lambda self: list(self._selector_options), notify=selectorChanged
    )
    selectorUnfinished = Property(
        "QVariantList", lambda self: list(self._selector_unfinished), notify=selectorChanged
    )

    def open_load_selector(self, title, options, unfinished):
        self._selector_title = str(title)
        self._selector_options = [dict(item) for item in (options or ())]
        self._selector_unfinished = [dict(item) for item in (unfinished or ())]
        self._selector_open = True
        self.selectorChanged.emit()

    @Slot()
    def closeSelector(self):
        if not self._selector_open:
            return
        self._selector_open = False
        self._selector_options = []
        self._selector_unfinished = []
        self.selectorChanged.emit()

    @Slot(str)
    def selectOption(self, key):
        if not self._selector_open:
            return
        normalized = str(key or "")
        self.closeSelector()
        if normalized:
            self.optionSelected.emit(normalized)

    @Slot(str)
    def selectUnfinished(self, stage_task_id):
        if not self._selector_open:
            return
        sid = str(stage_task_id or "")
        self.closeSelector()
        if sid:
            self.unfinishedSelected.emit(sid)

    def open(self, title, directory):
        self.requested.emit(title, QUrl.fromLocalFile(str(directory)))

    @Slot(QUrl)
    def selectedFile(self, url):
        self.selected.emit(url.toLocalFile())

    @Slot()
    def cancel(self):
        self.selection_cancelled.emit()
