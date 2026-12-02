"""History result selection dialog rendered by Qt Quick."""

from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtWidgets import QDialog, QVBoxLayout

from ..history_view_model import HistoryViewModel
from .host import QuickHost


class QuickHistoryResultsDialog(QDialog):
    def __init__(self, history: HistoryViewModel, *, log_callback=None, parent=None):
        super().__init__(parent)
        self.history = history
        self.log_callback = log_callback or (lambda _message: None)
        self.loaded_result = None
        self.setWindowTitle("选择历史结果")
        self.setModal(True)
        self.resize(760, 440)
        self.adapter = _HistoryAdapter(self)
        layout = QVBoxLayout(self)
        self.host = QuickHost(self)
        self.host.setMinimumSize(680, 340)
        self.host.load_component("HistoryResults.qml", {"adapter": self.adapter})
        layout.addWidget(self.host)
        self.adapter.load_requested.connect(self._load_selected)
        self.adapter.cancel_requested.connect(self.reject)
        self.adapter.refresh()

    def _load_selected(self):
        # The adapter exposes ``selectedIndex`` to QML; its Python-side state is
        # intentionally private. Selection is already mirrored into the view model
        # by ``_HistoryAdapter.select()``, so use that canonical selection here.
        row = self.history.selected
        if row is None or self.history.query is None:
            return
        try:
            self.loaded_result = self.history.query.load(row.result_id)
        except (OSError, ValueError) as error:
            self.log_callback(f"加载历史结果失败: {error}")
            self.adapter.set_error(f"加载历史结果失败: {error}")
            return
        self.accept()


class _HistoryAdapter(QObject):
    changed = Signal()
    load_requested = Signal()
    cancel_requested = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._rows = []
        self._selected_index = -1
        self._empty_text = "尚无历史结果：测量完成归档后结果会出现在这里。"
        self._error = ""

    @Property("QVariantList", notify=changed)
    def rows(self): return self._rows

    @Property(int, notify=changed)
    def selectedIndex(self): return self._selected_index

    @Property(bool, notify=changed)
    def hasSelection(self): return 0 <= self._selected_index < len(self._rows)

    @Property(bool, notify=changed)
    def empty(self): return not self._rows

    @Property(str, notify=changed)
    def emptyText(self): return self._empty_text

    @Property(str, notify=changed)
    def errorText(self): return self._error

    @Slot()
    def refresh(self):
        self._error = ""
        try:
            rows = self.parent().history.reload()
        except (OSError, ValueError, RuntimeError) as error:
            self.parent().history.reset_results()
            self._rows = []
            self._selected_index = -1
            self._empty_text = "读取历史结果失败，请刷新重试。"
            self.parent().log_callback(f"读取历史结果失败: {error}")
        else:
            self._rows = [
                {"filename": row.filename, "kind": row.file_type,
                 "source": row.source_label, "modified": row.modified_text}
                for row in rows
            ]
            self._selected_index = -1
            self._empty_text = "尚无历史结果：测量完成归档后结果会出现在这里。"
        self.changed.emit()

    @Slot(int)
    def select(self, index):
        self._error = ""
        self._selected_index = index if 0 <= index < len(self._rows) else -1
        self.parent().history.select(self._selected_index)
        self.changed.emit()

    @Slot()
    def loadSelected(self):
        if self.hasSelection:
            self.load_requested.emit()

    @Slot()
    def cancel(self): self.cancel_requested.emit()

    def set_error(self, message):
        self._error = message
        self.changed.emit()
