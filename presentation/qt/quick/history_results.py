"""History result selection dialog rendered by Qt Quick."""

from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtWidgets import QDialog, QVBoxLayout

from application.ports.gui_data_service import LoadedResultDto
from ..background_task import BackgroundTaskRunner
from ..history_view_model import HistoryViewModel
from .host import QuickHost


class QuickHistoryResultsDialog(QDialog):
    def __init__(self, history: HistoryViewModel, *, log_callback=None, parent=None):
        super().__init__(parent)
        self.history = history
        self.log_callback = log_callback or (lambda _message: None)
        self.loaded_result = None
        self._closed = False
        self._generation = 0
        self._runner = BackgroundTaskRunner(self)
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
        self.refresh()

    def refresh(self):
        if self._closed or self._runner.busy:
            return
        history = self.history
        query = history.query
        self._generation += 1
        generation = self._generation
        history.reset_results()
        self.adapter.set_rows([])
        self.adapter.set_error("")
        self._submit(
            lambda: history.list_rows(query),
            lambda rows: self._refresh_succeeded(generation, history, query, rows),
            lambda error: self._refresh_failed(generation, history, query, error),
        )

    def _submit(self, work, success, error):
        if self._closed or self._runner.busy:
            return None
        self.adapter.set_busy(True)
        generation = self._runner.submit(
            work,
            lambda value: self._current(generation, success, value),
            lambda exc: self._current(generation, error, exc),
            self._task_finished,
        )
        if generation is None:
            self.adapter.set_busy(False)
        return generation

    def _current(self, generation, callback, value):
        if not self._closed and generation == self._generation:
            callback(value)

    def _task_finished(self):
        if not self._closed:
            self.adapter.set_busy(False)

    def _is_current(self, generation, history, query):
        return (not self._closed and generation == self._generation
                and history is self.history and query is history.query)

    def _refresh_succeeded(self, generation, history, query, rows):
        if not self._is_current(generation, history, query):
            return
        history.apply_rows(rows)
        self.adapter.set_rows([
            {"filename": row.filename, "kind": row.file_type,
             "source": row.source_label, "modified": row.modified_text}
            for row in rows
        ])

    def _refresh_failed(self, generation, history, query, error):
        if not self._is_current(generation, history, query):
            return
        history.reset_results()
        self.adapter.set_rows([])
        self.adapter.set_error(f"读取历史结果失败，请刷新重试: {error}")
        self.log_callback(f"读取历史结果失败: {error}")

    def _load_selected(self):
        if self._closed or self._runner.busy:
            return
        # Selection is mirrored into the canonical view model by the adapter.
        history = self.history
        row = history.selected
        if row is None or history.query is None:
            return
        query = history.query
        result_id = row.result_id
        self._generation += 1
        generation = self._generation
        self.adapter.set_error("")
        self._submit(
            lambda: query.load(result_id),
            lambda dto: self._load_succeeded(generation, history, query, result_id, dto),
            lambda error: self._load_failed(generation, history, query, error),
        )

    def _load_succeeded(self, generation, history, query, result_id, dto):
        if not self._is_current(generation, history, query):
            return
        if not isinstance(dto, LoadedResultDto):
            self._load_failed(generation, history, query, TypeError("历史加载必须返回 LoadedResultDto"))
            return
        if dto.result_id != result_id:
            self._load_failed(generation, history, query, ValueError("历史加载返回了其他结果的数据"))
            return
        # accepted 槽必须能读到结果；有界 shutdown 失败时清回并保持窗口。
        self.loaded_result = dto
        if not self.done(QDialog.Accepted):
            self.loaded_result = None

    def _load_failed(self, generation, history, query, error):
        if not self._is_current(generation, history, query):
            return
        self.log_callback(f"加载历史结果失败: {error}")
        self.adapter.set_error(f"加载历史结果失败: {error}")

    def _shutdown(self):
        """返回 False 表示任务仍在运行；保持窗口和线程引用等待重试。"""
        self._generation += 1
        return self._runner.shutdown()

    def done(self, result):
        """有界收尾后关闭；超时保留窗口、runner 和回调接收对象供重试。"""
        if self._closed:
            return True
        if not self._shutdown():
            self.log_callback("历史任务仍在运行，请稍后重试关闭")
            return False
        self._closed = True
        super().done(result)
        return True

    def reject(self):
        self.done(QDialog.Rejected)

    def closeEvent(self, event):
        if self._closed or self.done(QDialog.Rejected):
            event.accept()
        else:
            event.ignore()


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
        self._busy = False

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

    @Property(bool, notify=changed)
    def busy(self): return self._busy

    def set_busy(self, busy):
        self._busy = busy
        self.changed.emit()

    def set_rows(self, rows):
        self._rows = rows
        self._selected_index = -1
        self._empty_text = "尚无历史结果：测量完成归档后结果会出现在这里。"
        self.parent().history.select(None)
        self.changed.emit()

    def set_error(self, message):
        self._error = message
        self.changed.emit()

    @Slot()
    def refresh(self):
        if not self._busy:
            self._error = ""
            self.parent().refresh()
            self.changed.emit()

    @Slot(int)
    def select(self, index):
        if self._busy:
            return
        self._error = ""
        self._selected_index = index if 0 <= index < len(self._rows) else -1
        self.parent().history.select(self._selected_index)
        self.changed.emit()

    @Slot()
    def loadSelected(self):
        if self.hasSelection and not self._busy:
            self.load_requested.emit()

    @Slot()
    def cancel(self): self.cancel_requested.emit()
