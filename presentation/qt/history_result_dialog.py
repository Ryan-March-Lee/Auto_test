"""选择历史结果对话框。

列表读取与结果加载均在专用 QThread 执行，GUI 只应用正式 DTO。取消只作废结果提交；
关闭有界等待，超时保留任务引用并允许重试。
"""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from application.ports.gui_data_service import LoadedResultDto

from .background_task import BackgroundTaskRunner
from .history_view_model import HistoryRow, HistoryViewModel
from .theme import set_button_variant

_RESULT_COLUMNS = ("文件名", "类型", "来源", "修改时间")

__all__ = ["HistoryResultDialog"]


class HistoryResultDialog(QDialog):
    """列出历史结果，返回用户选中的正式结果 DTO；取消时 ``loaded_result`` 为 ``None``。"""

    def __init__(
        self,
        history: HistoryViewModel,
        *,
        log_callback: Callable[[str], Any] | None = None,
        parent=None,
    ):
        if not isinstance(history, HistoryViewModel):
            raise TypeError("历史结果对话框必须使用只读 HistoryViewModel")
        super().__init__(parent)
        self.history = history
        self.log_callback = log_callback or (lambda _message: None)
        self.loaded_result: LoadedResultDto | None = None
        self._closed = False
        self._generation = 0
        self._runner = BackgroundTaskRunner(self)
        self._busy = False
        self.setWindowTitle("选择历史结果")
        self.setModal(True)
        self.resize(760, 440)
        self._build_ui()
        self.refresh()

    # -- 界面 ---------------------------------------------------------------

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(12)

        hint = QLabel("选择一条已归档的历史结果，加载到数据可视化页查看。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget()
        self.table.setColumnCount(len(_RESULT_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_RESULT_COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._sync_load_button)
        self.table.itemDoubleClicked.connect(lambda _item: self.accept())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column, width in ((1, 110), (2, 110), (3, 170)):
            header.setSectionResizeMode(column, QHeaderView.Fixed)
            self.table.setColumnWidth(column, width)
        layout.addWidget(self.table, 1)

        self.empty_hint = QLabel("尚无历史结果：测量完成归档后结果会出现在这里。")
        self.empty_hint.setObjectName("emptyHint")
        layout.addWidget(self.empty_hint)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        self.refresh_button = QPushButton("刷新")
        set_button_variant(self.refresh_button, "secondary")
        self.refresh_button.clicked.connect(self.refresh)
        buttons.addWidget(self.refresh_button)
        buttons.addStretch(1)
        self.cancel_button = QPushButton("取消")
        set_button_variant(self.cancel_button, "secondary")
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        self.load_button = QPushButton("加载选中结果")
        set_button_variant(self.load_button, "primary")
        self.load_button.setEnabled(False)
        self.load_button.clicked.connect(self.accept)
        buttons.addWidget(self.load_button)
        layout.addLayout(buttons)

    # -- 列表 ---------------------------------------------------------------

    def refresh(self):
        """后台读取历史结果并填表；读取失败时清空表格并保留失败原因。"""
        if self._closed or self._runner.busy:
            return
        query = self.history.query
        self._generation += 1
        generation = self._generation
        self._set_busy(True)
        self._submit(
            generation,
            lambda: self.history.list_rows(query),
            lambda rows: self._refresh_succeeded(generation, query, rows),
            lambda error: self._refresh_failed(generation, query, error),
        )

    def _refresh_succeeded(self, generation, query, rows):
        if generation != self._generation or query is not self.history.query:
            return
        self.history.apply_rows(rows)
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            for index, row in enumerate(rows):
                self.table.insertRow(index)
                for column, text in enumerate(_row_texts(row)):
                    _set_cell(self.table, index, column, text)
        self.empty_hint.setVisible(not rows)
        if not rows:
            self.empty_hint.setText("尚无历史结果：测量完成归档后结果会出现在这里。")
        self._sync_load_button()

    def _refresh_failed(self, generation, query, error):
        if generation != self._generation or query is not self.history.query:
            return
        self._clear_table()
        self.history.reset_results()
        self.empty_hint.setText("读取历史结果失败，请刷新重试。")
        self.empty_hint.setVisible(True)
        self.log_callback(f"读取历史结果失败: {error}")
        self._sync_load_button()

    def selected_row(self) -> HistoryRow | None:
        """当前选中的历史结果；未选中时返回 ``None``。"""
        return self.history.select(self.table.currentRow())

    def accept(self):
        """冻结所选行，后台加载；身份匹配后才接受对话框。"""
        if self._closed or self._runner.busy:
            return
        row = self.selected_row()
        if row is None:
            QMessageBox.warning(self, "选择历史结果", "请先选择一条历史结果")
            return
        query = self.history.query
        if query is None:
            QMessageBox.warning(self, "无法加载", "未配置历史结果查询服务")
            return
        self._generation += 1
        generation = self._generation
        self._set_busy(True)
        self._submit(
            generation,
            lambda: query.load(row.result_id),
            lambda dto: self._load_succeeded(generation, query, row.result_id, dto),
            lambda error: self._load_failed(generation, query, error),
        )

    def _load_succeeded(self, generation, query, result_id, dto):
        if generation != self._generation or query is not self.history.query:
            return
        if not isinstance(dto, LoadedResultDto):
            self._load_failed(generation, query, TypeError("历史加载必须返回 LoadedResultDto"))
            return
        if dto.result_id != result_id:
            self._load_failed(generation, query, ValueError("历史加载返回了其他结果的数据"))
            return
        # 接受对话框与取消/关窗共用有界收尾；不能绕过 done() 直接调用
        # QDialog.accept()，否则加载成功后会留下未 shutdown 的 runner。
        # done() 会同步发出 accepted，必须先让槽读到 DTO；超时则不得误交付。
        self.loaded_result = dto
        if not self.done(QDialog.Accepted):
            self.loaded_result = None

    def _load_failed(self, generation, query, error):
        if generation != self._generation or query is not self.history.query:
            return
        self.log_callback(f"加载历史结果失败: {error}")
        QMessageBox.warning(self, "无法加载", f"加载历史结果失败: {error}")

    # -- 内部工具 -----------------------------------------------------------

    def _submit(self, generation, work, success, error):
        submitted = self._runner.submit(
            work,
            lambda value: self._current(generation, success, value),
            lambda exc: self._current(generation, error, exc),
            self._task_finished,
        )
        if submitted is None:
            self._set_busy(False)

    def _current(self, generation, callback, value):
        if generation == self._generation and not self._closed:
            callback(value)

    def _task_finished(self):
        if not self._closed:
            self._set_busy(False)

    def _set_busy(self, busy):
        self._busy = busy
        self.refresh_button.setEnabled(not busy)
        self.table.setEnabled(not busy)
        self._sync_load_button()

    def _sync_load_button(self) -> None:
        """只有选中一行且没有后台任务时才能加载。"""
        self.load_button.setEnabled(not self._busy and self.selected_row() is not None)

    def _clear_table(self) -> None:
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)

    def _shutdown(self):
        self._generation += 1
        return self._runner.shutdown()

    def done(self, result):
        """有界收尾后结束对话框；超时保留窗口与任务供重试。"""
        if self._closed:
            return True
        if not self._shutdown():
            self.log_callback("历史任务仍在运行，请稍后重试关闭")
            return False
        self._closed = True
        self._set_busy(False)
        super().done(result)
        return True

    def reject(self):
        self.done(QDialog.Rejected)

    def closeEvent(self, event):
        if self._closed or self.done(QDialog.Rejected):
            event.accept()
        else:
            event.ignore()


def _row_texts(row: HistoryRow) -> tuple[str, ...]:
    """把一条历史结果排成表格文本；顺序与 ``_RESULT_COLUMNS`` 一致。"""
    return (
        row.filename,
        row.file_type,
        row.source_label,
        row.modified_text,
    )


def _set_cell(table: QTableWidget, row: int, column: int, text: str) -> None:
    """写入一个只读单元格；完整文本放进 tooltip。"""
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    item.setToolTip(text)
    table.setItem(row, column, item)
