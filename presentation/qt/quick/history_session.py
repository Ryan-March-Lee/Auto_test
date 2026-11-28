"""Read-only history projection for the independent workbench."""

from PySide6.QtCore import QObject, Property, Signal, Slot

from ..history_view_model import HistoryViewModel


class HistorySession(QObject):
    selectionChanged = Signal()
    rowsChanged = Signal()
    pickerChanged = Signal()
    changed = Signal()

    def __init__(self, query, *, parent, can_open, log):
        super().__init__(parent)
        self.history = HistoryViewModel(query)
        self._can_open = can_open
        self._log = log
        self._picker_open = False
        self._rows = []
        self._indices = []
        self._selection = -1
        self._error = ""

    pickerOpen = Property(bool, lambda self: self._picker_open, notify=pickerChanged)
    rows = Property("QVariantList", lambda self: self._rows, notify=rowsChanged)
    selectedIndex = Property(int, lambda self: self._selection, notify=selectionChanged)
    hasSelection = Property(bool, lambda self: self._selection >= 0, notify=selectionChanged)
    empty = Property(bool, lambda self: not self._rows, notify=rowsChanged)
    emptyText = Property(str, lambda self: "尚无历史结果：测量完成归档后结果会出现在这里。", constant=True)
    errorText = Property(str, lambda self: self._error, notify=selectionChanged)
    loadedName = Property(str, lambda self: self.history.loaded.filename if self.history.loaded else "", notify=changed)

    @Slot()
    def openPicker(self):
        if self._picker_open or not self._can_open():
            return
        self._picker_open = True
        self.refresh()
        self.pickerChanged.emit()

    @Slot()
    def refresh(self):
        if not self._picker_open:
            return
        self._rows = []
        self._indices = []
        self._error = ""
        self._selection = -1
        self.history.select(None)
        try:
            rows = self.history.reload()
        except (OSError, ValueError, RuntimeError) as error:
            self.history.reset_results()
            self._selection_error(f"读取历史结果失败：{error}")
        else:
            groups = {}
            for index, row in enumerate(rows):
                groups.setdefault(row.file_type, []).append((index, row))
            for kind, group in groups.items():
                for offset, (index, row) in enumerate(group):
                    self._indices.append(index)
                    self._rows.append({
                        "filename": row.filename, "kind": row.file_type, "source": row.source_label,
                        "modified": row.modified_text, "group": kind if offset == 0 else "",
                    })
        self.rowsChanged.emit()
        self.selectionChanged.emit()

    @Slot(int)
    def select(self, index):
        if not self._picker_open or not 0 <= index < len(self._indices):
            return
        self._selection = index
        self._error = ""
        self.history.select(self._indices[index])
        self.selectionChanged.emit()

    @Slot()
    def loadSelected(self):
        if not self._picker_open or not self.hasSelection:
            return
        try:
            result = self.history.load_selected()
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            self._selection_error(f"加载历史结果失败：{error}")
            return
        self.cancel()
        self.changed.emit()
        self._log(f"已加载{result.label}数据：{result.filename}（结果 {result.result_id}）")

    def _selection_error(self, message):
        self._error = message
        self.selectionChanged.emit()
        self._log(message)

    @Slot()
    def cancel(self):
        if self._picker_open:
            self._picker_open = False
            self._selection = -1
            self.history.select(None)
            self.selectionChanged.emit()
            self.pickerChanged.emit()
