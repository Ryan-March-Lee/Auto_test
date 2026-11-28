"""Read-only history projection for the independent workbench."""

from pathlib import Path, PureWindowsPath

from PySide6.QtCore import QObject, Property, QStandardPaths, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from application.dto import CableLossMeasurementResult
from application.dto.export_requests import ExportFormat, ExportRequest
from application.dto.run_history import ResultReportLocation, ResultReportState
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
    actionsChanged = Signal()
    exportChanged = Signal()
    exportRequested = Signal(int, str, str, QUrl)

    def __init__(self, query, *, reports, exports, parent, can_open, log):
        super().__init__(parent)
        self.history = HistoryViewModel(query)
        self._can_open = can_open
        self._log = log
        self._reports = reports
        self._exports = exports
        self._pending_export = None
        self._export_revision = 0
        self._report_available = False
        self._report_hint = "请先加载历史结果"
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
    exportRevision = Property(int, lambda self: self._pending_export[0] if self._pending_export else 0,
                              notify=exportChanged)
    actionsEnabled = Property(bool, lambda self: self._can_open() and not self.pickerOpen
                              and not self.exportRevision, notify=actionsChanged)
    reportAvailable = Property(bool, lambda self: self._report_available, notify=changed)
    reportHint = Property(str, lambda self: self._report_hint, notify=changed)
    supportsDetailedExport = Property(bool, lambda self: self._supports_export(ExportFormat.CSV), notify=changed)

    def use_services(self, services):
        if self.history.query is services.results:
            return
        self.cancel()
        self.invalidate_export()
        self.history = HistoryViewModel(services.results)
        self._reports = services.run_history
        self._exports = services.export_requests
        self._reset_picker_rows()
        self._set_feedback("")
        self._plot.adapter.set_frequency_navigation((), -1, False)
        self._plot.clear_plots()
        self.frequencyChanged.emit()
        self.rowsChanged.emit()
        self.selectionChanged.emit()
        self.refresh_report()

    @Property(str, notify=frequencyChanged)
    def frequencyText(self):
        frequency = self.history.current_frequency
        if frequency is None:
            return ""
        return f"{frequency:g} GHz ({self.history.frequency_index + 1}/{self.history.frequency_count})"

    @Slot()
    def openPicker(self):
        if not self.actionsEnabled:
            return
        self._picker_open = True
        self.pickerChanged.emit()
        self.actionsChanged.emit()
        self.refresh()

    def _reset_picker_rows(self):
        self._rows = []
        self._indices = []
        self._error = ""
        self._selection = -1
        self.history.reset_results()

    @Slot()
    def refresh(self):
        if not self._picker_open:
            return
        self._reset_picker_rows()
        try:
            rows = self.history.reload()
        except (OSError, ValueError, RuntimeError, TypeError) as error:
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
        self.refresh_report()
        self._log(f"已加载{result.label}数据：{result.filename}（结果 {result.result_id}）")

    def _set_feedback(self, text):
        self._feedback = text
        self.feedbackChanged.emit()
        if text:
            self._log(text)

    def refresh_report(self):
        loaded = self.history.loaded
        location = None
        if loaded is None:
            hint = "请先加载历史结果"
        elif not loaded.result.is_amplifier:
            hint = "只有功放测试结果有归档报告"
        else:
            try:
                report = self._reports.report_for_result(loaded.result_id)
                if not isinstance(report, ResultReportLocation) or report.result_id != loaded.result_id:
                    raise ValueError("报告定位未返回当前结果的位置")
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                hint = f"无法定位测试报告：{error}"
            else:
                if report.state is ResultReportState.AVAILABLE:
                    location = report.location
                hint = "打开归档报告" if location else report.reason or "当前结果没有可打开的最终报告"
        self._report_available = location is not None
        self._report_hint = hint
        self.changed.emit()
        return location

    @Slot()
    def openReport(self):
        if self.history.loaded is None or not self.actionsEnabled:
            return
        location = self.refresh_report()
        if location is None:
            self._set_feedback(self._report_hint)
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(location)):
            self._set_feedback(f"系统无法打开测试报告：{location}")
        else:
            self._set_feedback(f"已请求系统打开测试报告：{location}")

    def _supports_export(self, export_format):
        loaded = self.history.loaded
        return loaded is not None and export_format.supports_result(is_amplifier=loaded.result.is_amplifier)

    @Slot(str)
    def requestExport(self, format_name):
        loaded = self.history.loaded
        if loaded is None or not self.actionsEnabled:
            return
        try:
            export_format = ExportFormat(format_name)
        except ValueError:
            self._set_feedback(f"未知导出格式：{format_name}")
            return
        if not self._supports_export(export_format):
            self._set_feedback(f"只有功放测试结果支持 {export_format.label} 导出")
            return
        if not export_format.needs_target:
            self._export(loaded.result_id, export_format)
            return
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        folder = Path(directory) if directory else Path.home()
        if not folder.is_dir():
            folder = Path.home()
        filename = f"{Path(loaded.filename).stem}.{export_format.suffix}"
        self._export_revision += 1
        self._pending_export = (self._export_revision, loaded, export_format)
        self.exportChanged.emit()
        self.actionsChanged.emit()
        self.exportRequested.emit(self._export_revision, export_format.label, export_format.suffix,
                                  QUrl.fromLocalFile(str(folder / filename)))

    @Slot(int, QUrl)
    def acceptExport(self, revision, url):
        pending = self._pending_export
        if pending is None or pending[0] != revision:
            return
        self.invalidate_export()
        _, loaded, export_format = pending
        if loaded is not self.history.loaded or not self.actionsEnabled:
            return
        target = url.toLocalFile()
        if (not url.isLocalFile() or url.host() or PureWindowsPath(target).drive.startswith("\\\\")
                or not Path(target).is_absolute()):
            self._set_feedback("另存失败：请选择本机文件，暂不支持 UNC 共享路径")
            return
        self._export(loaded.result_id, export_format, target)

    @Slot(int)
    def cancelExport(self, revision):
        if revision == self.exportRevision:
            self.invalidate_export()

    @Slot(int)
    def exportDialogFailed(self, revision):
        if self.exportRevision == revision:
            self.invalidate_export()
            self._set_feedback("无法打开另存对话框")

    def invalidate_export(self):
        if self._pending_export is not None:
            self._pending_export = None
            self.exportChanged.emit()
            self.actionsChanged.emit()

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
            self.actionsChanged.emit()
