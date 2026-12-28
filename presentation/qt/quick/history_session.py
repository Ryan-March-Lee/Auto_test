"""Read-only history projection for the independent workbench."""

from pathlib import Path, PureWindowsPath

from PySide6.QtCore import QObject, Property, QStandardPaths, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from application.dto import CableLossMeasurementResult
from application.dto.export_requests import ExportFormat, ExportOutcome, ExportRequest
from application.dto.run_history import ResultReportLocation, ResultReportState
from ..background_task import BackgroundTaskRunner
from ..history_view_model import HistoryViewModel
from ..plot_figure import ALL_PANELS, CABLE_LOSS_PANELS, DRIVER_MAPPING_PANELS, compression_target_bands
from ..theme import TOKENS
from .plot import QuickPlot


class _HistoryActionsAdapter(QObject):
    """Bridge ``HistoryActions.qml`` to the history session."""

    changed = Signal()

    def __init__(self, session):
        super().__init__(session)
        self._session = session

    @Property(bool, notify=changed)
    def canOpenReport(self):
        return bool(self._session.reportAvailable and self._session.actionsEnabled)

    @Property(bool, notify=changed)
    def canSave(self):
        return bool(self._session.actionsEnabled and self._session.loadedName)

    @Property(bool, notify=changed)
    def hasPrevious(self):
        return bool(self._session.history.has_previous)

    @Property(bool, notify=changed)
    def hasNext(self):
        return bool(self._session.history.has_next)

    @Property(str, notify=changed)
    def frequencyText(self):
        return self._session.frequencyText or "未加载数据"

    @Property(str, notify=changed)
    def reportHint(self):
        return self._session.reportHint

    @Property(str, constant=True)
    def borderColor(self):
        return TOKENS["border"]

    @Property(str, constant=True)
    def secondaryText(self):
        return TOKENS["text_secondary"]

    @Slot(str)
    def request(self, action):
        if action == "load":
            self._session.openPicker()
        elif action == "report":
            self._session.openReport()
        elif action == "json":
            self._session.requestExport("json")
        elif action == "csv":
            self._session.requestExport("csv")
        elif action == "reportCopy":
            self._session.requestExport("report")
        elif action == "previous":
            self._session.previousFrequency()
        elif action == "next":
            self._session.nextFrequency()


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
        self._runner = BackgroundTaskRunner(self)
        self._generation = 0
        self._closed = False
        self._report_refresh_pending = False
        self._pending_export = None
        self._export_revision = 0
        self._report_available = False
        self._report_hint = "请先加载一条历史结果"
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
        self._actions = _HistoryActionsAdapter(self)
        for signal in (self.changed, self.selectionChanged, self.pickerChanged,
                       self.frequencyChanged, self.actionsChanged, self.exportChanged):
            signal.connect(self._actions.changed)

    historyActions = Property(QObject, lambda self: self._actions, constant=True)

    pickerOpen = Property(bool, lambda self: self._picker_open, notify=pickerChanged)
    rows = Property("QVariantList", lambda self: self._rows, notify=rowsChanged)
    selectedIndex = Property(int, lambda self: self._selection, notify=selectionChanged)
    hasSelection = Property(bool, lambda self: self._selection >= 0, notify=selectionChanged)
    empty = Property(bool, lambda self: not self._rows, notify=rowsChanged)
    emptyText = Property(str, lambda self: "尚无历史结果：测量完成归档后结果会出现在这里。", constant=True)
    errorText = Property(str, lambda self: self._error, notify=selectionChanged)
    busy = Property(bool, lambda self: self._runner.busy, notify=actionsChanged)
    loadedName = Property(str, lambda self: self.history.loaded.filename if self.history.loaded else "", notify=changed)
    plot = Property(QObject, lambda self: self._plot, constant=True)
    feedback = Property(str, lambda self: self._feedback, notify=feedbackChanged)
    exportRevision = Property(int, lambda self: self._pending_export[0] if self._pending_export else 0,
                              notify=exportChanged)
    actionsEnabled = Property(bool, lambda self: self._can_open() and not self.pickerOpen
                              and not self.exportRevision and not self.busy and not self._closed,
                              notify=actionsChanged)
    reportAvailable = Property(bool, lambda self: self._report_available, notify=changed)
    reportHint = Property(str, lambda self: self._report_hint, notify=changed)
    supportsDetailedExport = Property(bool, lambda self: self._supports_export(ExportFormat.CSV), notify=changed)

    @property
    def _service_identity(self):
        return (self.history.query, self._reports, self._exports)

    def use_services(self, services):
        identity = (services.results, services.run_history, services.export_requests)
        current = self._service_identity
        if all(new is old for new, old in zip(identity, current)):
            return
        self.cancel()
        self.invalidate_export()
        self.history = HistoryViewModel(services.results)
        self._reports, self._exports = services.run_history, services.export_requests
        self._reset_picker_rows()
        self._set_feedback("")
        self._plot.adapter.set_frequency_navigation((), -1, False)
        self._plot.clear_plots()
        self.frequencyChanged.emit()
        self.rowsChanged.emit()
        self.selectionChanged.emit()
        self.changed.emit()
        self.refresh_report()

    @Property(str, notify=frequencyChanged)
    def frequencyText(self):
        frequency = self.history.current_frequency
        if frequency is None:
            return ""
        return f"{frequency} GHz ({self.history.frequency_index + 1}/{self.history.frequency_count})"

    def _invalidate_task(self):
        self._runner.cancel()
        self._generation += 1
        self.busyChanged.emit()
        self.actionsChanged.emit()

    busyChanged = Signal()

    def _submit(self, work, success, error=None, finished=None):
        if self._closed:
            return None
        session_generation = self._generation
        generation = self._runner.submit(
            work,
            lambda value: self._if_current(session_generation, success, value),
            None if error is None else lambda exc: self._if_current(session_generation, error, exc),
            lambda: self._task_finished(session_generation, finished),
        )
        if generation is None:
            return None
        self.busyChanged.emit()
        self.actionsChanged.emit()
        return generation

    def _if_current(self, generation, callback, value):
        if generation == self._generation and not self._closed:
            callback(value)

    def _task_finished(self, _generation, callback):
        # 业务回调只对当前 generation 生效；finished 是生命周期收尾，即使任务被
        # 连续作废多次也须执行，否则 QML 会一直保留禁用态。
        if callback is not None:
            callback()
        self.busyChanged.emit()
        self.actionsChanged.emit()
        self._consume_pending_report_refresh()

    def _consume_pending_report_refresh(self) -> None:
        """当前任务已退出后，合并补做一次当前 loaded/service 的状态刷新。"""
        if self._closed or self._runner.busy or not self._report_refresh_pending:
            return
        self._report_refresh_pending = False
        self.refresh_report()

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
        if not self._picker_open or self._runner.busy or self._closed:
            return
        self._reset_picker_rows()
        query = self.history.query
        history = self.history
        generation = self._generation
        self.rowsChanged.emit()
        self.selectionChanged.emit()
        self._submit(
            lambda: history.list_rows(query),
            lambda rows: self._apply_rows(generation, query, rows),
            lambda error: self._apply_rows_error(generation, query, error),
        )

    def _apply_rows(self, generation, query, rows):
        if generation != self._generation or query is not self.history.query:
            return
        self.history.apply_rows(rows)
        groups = {}
        for index, row in enumerate(rows):
            groups.setdefault(row.file_type, []).append((index, row))
        self._indices = []
        self._rows = []
        for kind, group in groups.items():
            for offset, (index, row) in enumerate(group):
                self._indices.append(index)
                self._rows.append({
                    "filename": row.filename, "kind": row.file_type, "source": row.source_label,
                    "modified": row.modified_text, "group": kind if offset == 0 else "",
                })
        self._selection = -1
        self.rowsChanged.emit()
        self.selectionChanged.emit()

    def _apply_rows_error(self, generation, query, error):
        if generation != self._generation or query is not self.history.query:
            return
        self.history.reset_results()
        self._selection_error(f"读取历史结果失败：{error}")

    @Slot(int)
    def select(self, index):
        if not self._picker_open or self.busy or not 0 <= index < len(self._indices):
            return
        self._selection = index
        self._error = ""
        self.history.select(self._indices[index])
        self.selectionChanged.emit()

    @Slot()
    def loadSelected(self):
        if not self._picker_open or not self.hasSelection or self.busy or self._closed:
            return
        query = self.history.query
        row = self.history.selected
        if query is None or row is None:
            return
        generation = self._generation
        self._submit(
            lambda: query.load(row.result_id),
            lambda dto: self._apply_loaded(generation, query, row.result_id, dto),
            lambda error: self._if_current(
                generation, lambda exc: self._selection_error(f"加载历史结果失败：{exc}"), error
            ),
            self._refresh_report_after_task,
        )

    def _apply_loaded(self, generation, query, result_id, dto):
        if generation != self._generation or query is not self.history.query:
            return
        try:
            view = self.history.show(dto, expected_result_id=result_id)
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            self._selection_error(f"加载历史结果失败：{error}")
            return
        self._picker_open = False
        self._selection = -1
        self.history.select(None)
        self._set_feedback("")
        if isinstance(view.result, CableLossMeasurementResult):
            panels = CABLE_LOSS_PANELS
        else:
            panels = ALL_PANELS if view.result.is_amplifier else DRIVER_MAPPING_PANELS
        self._plot.set_panels(panels)
        self._plot.clear_plots()
        self._update_frequency()
        self.pickerChanged.emit()
        self.selectionChanged.emit()
        self.changed.emit()
        self._log(f"已加载{view.label}数据：{view.filename}（结果 {view.result_id}）")
        # QML 关闭选择器会作废 generation，但加载本身已经成功；报告刷新应在线程
        # 收尾后执行，不能被这次 UI 生命周期取消误伤。
        self._report_refresh_pending = True

    def _refresh_report_after_task(self):
        if not self._report_refresh_pending:
            return
        self._report_refresh_pending = False
        if self.history.loaded is not None and not self._closed:
            # runner 已在调用 finished 回调前清空当前任务引用。
            self.refresh_report()

    def _set_feedback(self, text):
        self._feedback = text
        self.feedbackChanged.emit()
        if text:
            self._log(text)

    def refresh_report(self):
        """后台刷新报告状态，不调用系统打开动作。"""
        return self._locate_report(self.history.loaded)

    def _locate_report(self, loaded, *, open_after_success=False):
        """状态刷新与打开共用一次后台定位；打开意图只对当前成功任务生效。"""
        reports = self._reports
        generation = self._generation
        if loaded is None or self._closed:
            self._set_report(None, "请先加载一条历史结果")
            return None
        # S4.3：三类报告统一由应用层 report_for_result 按归属判定（新阶段任务三类都查
        # manifest REPORT；旧历史非主功放仍返回 NOT_APPLICABLE）。这里不提前按阶段拦截。
        self._set_report(None, "正在定位测试报告…")
        self._report_refresh_pending = True
        self.busyChanged.emit()
        self.actionsChanged.emit()
        if self._runner.busy:
            return None
        self._report_refresh_pending = False
        submitted = self._submit(
            lambda: reports.report_for_result(loaded.result_id),
            lambda report: self._finish_report(
                generation, loaded, reports, report, open_after_success
            ),
            lambda error: self._finish_report_error(
                generation, loaded, reports, error, open_after_success
            ),
        )
        return submitted

    def _report_is_current(self, generation, loaded, reports):
        return (generation == self._generation and self._service_identity[1] is reports
                and self.history.loaded is loaded)

    def _finish_report(self, generation, loaded, reports, report, open_after_success):
        if not self._report_is_current(generation, loaded, reports):
            return
        if not isinstance(report, ResultReportLocation) or report.result_id != loaded.result_id:
            message = "无法定位测试报告：报告定位未返回当前结果的位置"
            self._set_report(None, message)
            if open_after_success:
                self._set_feedback(message)
            return
        location = report.location if report.state is ResultReportState.AVAILABLE else None
        hint = (
            "打开归档报告"
            if location
            else (report.reason or self._default_report_hint(report.state))
        )
        self._set_report(location, hint)
        if not open_after_success:
            return
        if location is None:
            self._set_feedback(hint)
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(location)):
            self._set_feedback(f"系统无法打开测试报告：{location}")
        else:
            self._set_feedback(f"已请求系统打开测试报告：{location}")

    def _finish_report_error(self, generation, loaded, reports, error, open_after_success):
        if not self._report_is_current(generation, loaded, reports):
            return
        message = f"无法定位测试报告：{error}"
        self._set_report(None, message)
        if open_after_success:
            self._set_feedback(message)

    @staticmethod
    def _default_report_hint(state):
        """端口未给出 ``reason`` 时的按状态兜底提示；有 ``reason`` 时原样透传保持旧契约。"""

        return {
            ResultReportState.PENDING: "测试报告待生成（pending），完成后可打开",
            ResultReportState.MISSING: "归档报告文件缺失",
            ResultReportState.UNAVAILABLE: "当前测试报告不可用，无法打开",
            ResultReportState.NOT_APPLICABLE: "该结果不适用测试报告",
        }.get(state, "当前结果没有可打开的最终报告")

    def _set_report(self, location, hint):
        self._report_available = location is not None
        self._report_hint = hint
        self.changed.emit()

    @Slot()
    def openReport(self):
        loaded = self.history.loaded
        if loaded is None or not self.actionsEnabled:
            return
        self._locate_report(loaded, open_after_success=True)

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
            self._export(loaded, export_format)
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
        self._export(loaded, export_format, target)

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

    def _export(self, loaded, export_format, target=None):
        # 在提交后台任务前冻结服务、loaded DTO 和完整请求；worker 不读取会话状态。
        exports = self._exports
        generation = self._generation
        request = ExportRequest(loaded.result_id, export_format, target)
        self._submit(
            lambda: exports.execute(request),
            lambda outcome: self._export_succeeded(generation, exports, loaded, request, outcome),
            lambda error: self._export_failed(generation, exports, loaded, request, error),
        )

    def _export_current(self, generation, exports, loaded, request):
        return (generation == self._generation and self._service_identity[2] is exports
                and self.history.loaded is loaded
                and loaded.result_id == request.result_id)

    def _export_succeeded(self, generation, exports, loaded, request, outcome):
        if not self._export_current(generation, exports, loaded, request):
            return
        if (not isinstance(outcome, ExportOutcome) or outcome.result_id != request.result_id
                or outcome.format is not request.format):
            self._set_feedback("另存失败：导出服务返回了其他结果或格式")
            return
        self._set_feedback(f"{outcome.format.label} 已另存：{outcome.artifact_path}")

    def _export_failed(self, generation, exports, loaded, request, error):
        if self._export_current(generation, exports, loaded, request):
            self._set_feedback(f"另存失败：{error}")

    def _update_frequency(self):
        loaded = self.history.loaded
        index = self.history.frequency_index
        self._plot.adapter.set_frequency_navigation(loaded.frequencies, index, False)
        self._plot.set_target_bands(compression_target_bands(*loaded.compression_target_at(index)))
        self._plot.update_plot(loaded.plot_record(index))
        self.frequencyChanged.emit()

    @Slot()
    def previousFrequency(self):
        self._previous_frequency()

    @Slot()
    def nextFrequency(self):
        self._next_frequency()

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
        self._invalidate_task()
        if self._picker_open:
            self._picker_open = False
            self._selection = -1
            self.history.select(None)
            self.selectionChanged.emit()
            self.pickerChanged.emit()
            self.actionsChanged.emit()

    @Slot()
    def close(self):
        """关窗入口：有界停机，失败保留任务引用供下一次重试。"""
        self._report_refresh_pending = False
        if not self._runner.shutdown():
            return False
        self._closed = True
        return True
