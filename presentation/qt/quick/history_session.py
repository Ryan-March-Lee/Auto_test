"""Read-only history projection for the independent workbench."""

from pathlib import Path

from PySide6.QtCore import QObject, Property, QStandardPaths, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from application.dto import CableLossMeasurementResult
from application.dto.export_requests import ExportFormat, ExportRequest
from application.dto.run_history import ResultReportState
from ..history_view_model import HistoryViewModel
from ..realtime_plot import ALL_PANELS, CABLE_LOSS_PANELS, DRIVER_MAPPING_PANELS, compression_target_bands
from .plot import QuickPlot


class HistorySession(QObject):
    selectionChanged = Signal()
    rowsChanged = Signal()
    pickerChanged = Signal()
    changed = Signal()
    frequencyChanged = Signal()
    feedbackChanged = Signal()
    exportRequested = Signal(str, str, QUrl)

    def __init__(self, query, *, reports, exports, parent, can_open, log):
        super().__init__(parent)
        self.history = HistoryViewModel(query)
        self._can_open = can_open
        self._log = log
        self._reports = reports
        self._exports = exports
        self._pending_export = None
        self._feedback = ""
        self._picker_open = False
        self._rows = []
        self._indices = []
        self._selection = -1
        self._error = ""
        self._plot = QuickPlot("history", self, draw_interval_ms=0)
        adapter = self._plot.adapter
        adapter.previous_requested.connect(self._previous_frequency)
        adapter.next_requested.connect(self._next_frequency)
        adapter.frequency_selected.connect(self._select_frequency)

    pickerOpen = Property(bool, lambda self: self._picker_open, notify=pickerChanged)
    rows = Property("QVariantList", lambda self: self._rows, notify=rowsChanged)
    selectedIndex = Property(int, lambda self: self._selection, notify=selectionChanged)
    hasSelection = Property(bool, lambda self: self._selection >= 0, notify=selectionChanged)
    empty = Property(bool, lambda self: not self._rows, notify=rowsChanged)
    emptyText = Property(str, lambda self: "尚无历史结果：测量完成归档后结果会出现在这里。", constant=True)
    errorText = Property(str, lambda self: self._error, notify=selectionChanged)
    loadedName = Property(str, lambda self: self.history.loaded.filename if self.history.loaded else "", notify=changed)
    plot = Property(QObject, lambda self: self._plot, constant=True)
    feedback = Property(str, lambda self: self._feedback, notify=feedbackChanged)

    def use_services(self, services):
        if self.history.query is services.results:
            return
        self.cancel()
        self.cancelExport()
        self.history = HistoryViewModel(services.results)
        self._reports = services.run_history
        self._exports = services.export_requests
        self._set_feedback("")
        self._plot.adapter.set_frequency_navigation((), -1, False)
        self._plot.clear_plots()
        self.frequencyChanged.emit()
        self.changed.emit()

    @Property(str, notify=frequencyChanged)
    def frequencyText(self):
        frequency = self.history.current_frequency
        if frequency is None:
            return ""
        return f"{frequency:g} GHz ({self.history.frequency_index + 1}/{self.history.frequency_count})"

    @Slot()
    def openPicker(self):
        if self._picker_open or self._pending_export is not None or not self._can_open():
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
        self._set_feedback("")
        if isinstance(result.result, CableLossMeasurementResult):
            panels = CABLE_LOSS_PANELS
        else:
            panels = ALL_PANELS if result.result.is_amplifier else DRIVER_MAPPING_PANELS
        self._plot.set_panels(panels)
        self._plot.clear_plots()
        self._update_frequency()
        self.changed.emit()
        self._log(f"已加载{result.label}数据：{result.filename}（结果 {result.result_id}）")

    def _set_feedback(self, text):
        self._feedback = text
        self.feedbackChanged.emit()
        if text:
            self._log(text)

    @Slot()
    def openReport(self):
        loaded = self.history.loaded
        if loaded is None or self._pending_export is not None or not self._can_open():
            return
        try:
            report = self._reports.report_for_result(loaded.result_id)
        except (OSError, ValueError, RuntimeError) as error:
            self._set_feedback(f"无法定位测试报告：{error}")
            return
        if report.state is not ResultReportState.AVAILABLE:
            self._set_feedback(report.reason or "当前结果没有可打开的最终报告")
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(report.location)):
            self._set_feedback(f"系统无法打开测试报告：{report.location}")
        else:
            self._set_feedback(f"已打开测试报告：{report.location}")

    @Slot(str)
    def requestExport(self, format_name):
        loaded = self.history.loaded
        if loaded is None or self._pending_export is not None or not self._can_open():
            return
        try:
            export_format = ExportFormat(format_name)
        except ValueError:
            self._set_feedback(f"未知导出格式：{format_name}")
            return
        if not export_format.needs_target:
            self._export(loaded.result_id, export_format)
            return
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        folder = Path(directory) if directory else Path.home()
        if not folder.is_dir():
            folder = Path.home()
        filename = f"{Path(loaded.filename).stem}.{export_format.suffix}"
        self._pending_export = (loaded, export_format)
        self.exportRequested.emit(export_format.label, export_format.suffix,
                                  QUrl.fromLocalFile(str(folder / filename)))

    @Slot(QUrl)
    def acceptExport(self, url):
        pending, self._pending_export = self._pending_export, None
        if pending is None or pending[0] is not self.history.loaded or not self._can_open():
            return
        loaded, export_format = pending
        target = url.toLocalFile()
        if not url.isLocalFile() or not Path(target).is_absolute():
            self._set_feedback("另存失败：请选择本地文件")
            return
        self._export(loaded.result_id, export_format, target)

    @Slot()
    def cancelExport(self):
        self._pending_export = None

    def _export(self, result_id, export_format, target=None):
        try:
            outcome = self._exports.execute(ExportRequest(result_id, export_format, target))
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            self._set_feedback(f"另存失败：{error}")
            return
        self._set_feedback(f"{outcome.format.label} 已另存：{outcome.artifact_path}")

    def _update_frequency(self):
        loaded = self.history.loaded
        index = self.history.frequency_index
        self._plot.adapter.set_frequency_navigation(loaded.frequencies, index, False)
        self._plot.set_target_bands(compression_target_bands(*loaded.compression_target_at(index)))
        self._plot.update_plot(loaded.plot_record(index))
        self.frequencyChanged.emit()

    def _previous_frequency(self):
        if self.history.previous_frequency():
            self._update_frequency()

    def _next_frequency(self):
        if self.history.next_frequency():
            self._update_frequency()

    def _select_frequency(self, frequency):
        if self.history.loaded is None:
            return
        try:
            index = self.history.loaded.frequencies.index(frequency)
        except ValueError:
            return
        if index != self.history.frequency_index and self.history.select_frequency(index):
            self._update_frequency()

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
