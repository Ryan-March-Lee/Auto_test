"""历史结果加载、频率浏览、最终报告查看与“另存为”入口。

页面只渲染控件并把用户动作转发出去：

- 历史列表、选中项、已加载结果和频率浏览都在只读视图模型里，页面不解析结果文档、
  不访问文件路径；加载时通过“选择历史结果”对话框列出可选结果（见
  ``history_result_dialog``）；
- 绘图数据由视图模型一次性从正式结果 DTO 的显式属性构建；当前频点结果自带
  压缩目标（``compression_type`` + ``small_signal_gain_db``）时，增益图画出目标
  增益带，没有目标就明确不画；
- “打开测试报告”只针对**当前已加载结果**：页面把结果标识交给
  ``RunHistoryServicePort.report_for_result()``，由应用层定位同一次运行归档的最终
  报告，页面不解析结果标识、不判断产物类型；
- “另存为”只针对**当前已加载结果**：页面把结果标识交给
  ``ResultExportServicePort`` 执行 ``ExportRequest``（JSON / CSV / 测试报告由菜单选择），
  不再自己调用报告服务，也不再在未加载结果时回退到“最新结果”。
"""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from application.dto import CableLossMeasurementResult, MeasurementResult
from application.dto.export_requests import (
    ExportFormat,
    ExportOutcome,
    ExportRequest,
)
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import (
    ResultExportServicePort,
    RunHistoryServicePort,
)
from .quick.history_results import QuickHistoryResultsDialog
from .background_task import BackgroundTaskRunner
from .history_view_model import (
    HistoryViewModel,
    result_kind,
    result_plot_series,
)
from .frequency_filmstrip import FrequencyFilmstrip
from .measurement_surface import (
    CONTROL_SURFACE,
    RESULT_SURFACE,
    build_surface,
    hairline,
    section_caption,
)
from .plot_figure import (
    ALL_PANELS,
    CABLE_LOSS_PANELS,
    DRIVER_MAPPING_PANELS,
    PlotTargetBand,
    compression_target_bands,
)
from .quick.plot_widget import QuickPlotWidget
from .quick.history_actions import QuickHistoryActions
from .theme import MEASUREMENT_LEFT_PANEL_WIDTH

HistoryResultDialog = QuickHistoryResultsDialog

_EXPORT_FILTERS = {
    ExportFormat.JSON: "JSON files (*.json)",
    ExportFormat.CSV: "CSV files (*.csv)",
}
# “另存为”菜单：一个入口覆盖 JSON、CSV 与测试报告副本，具体格式由用户选择。
_SAVE_AS_ACTIONS = (
    ("JSON…", ExportFormat.JSON),
    ("CSV…", ExportFormat.CSV),
    ("测试报告…", ExportFormat.REPORT),
)
_REPORT_HINT_UNLOADED = "请先加载一条历史结果"
_REPORT_HINT_READY = "打开这次运行归档的最终报告"
_REPORT_HINT_NO_SERVICE = "未装配历史运行服务，无法打开测试报告"
_REPORT_HINT_NO_REPORT = "当前结果没有可打开的最终报告"

class _ExportMenuAction:
    def __init__(self, text):
        self._text = text

    def text(self):
        return self._text


class _ExportMenuProxy:
    def actions(self):
        return [_ExportMenuAction(text) for text, _format in _SAVE_AS_ACTIONS]

__all__ = [
    "VisualizationPage",
    "result_kind",
    "result_plot_series",
]


def _save_dialog_title(export_format: ExportFormat) -> str:
    """“另存为”文件对话框标题；测试报告不使用文件对话框。"""
    if export_format is ExportFormat.JSON:
        return "另存结果"
    if export_format is ExportFormat.CSV:
        return "另存 CSV"
    raise ValueError(f"该格式不使用文件对话框: {export_format}")


def _save_action_text(export_format: ExportFormat) -> str:
    """日志里区分“另存为”和“生成报告副本”，避免文案与操作不符。"""
    if export_format is ExportFormat.REPORT:
        return "测试报告副本生成"
    return f"{export_format.label} 另存为"


def _suggested_filename(filename: str, suffix: str | None) -> str:
    """文件对话框的默认文件名；后缀与导出格式一致。"""
    if suffix is None:
        raise ValueError("该格式不使用默认文件名")
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return f"{stem}.{suffix.lstrip('.')}"


class VisualizationPage(QWidget):
    """独立持有历史查看状态，不访问仪器或 measurement worker。"""

    def __init__(
        self,
        *,
        history: HistoryViewModel,
        chooser: Callable[[], Any] | None = None,
        export_service: ResultExportServicePort | None = None,
        run_history_service: RunHistoryServicePort | None = None,
        log_callback: Callable[[str], Any] | None = None,
        parent=None,
    ):
        if not isinstance(history, HistoryViewModel):
            raise TypeError("可视化页必须使用只读 HistoryViewModel")
        if export_service is not None and not callable(
            getattr(export_service, "execute", None)
        ):
            raise TypeError("导出必须走导出用例的 execute(request)")
        if run_history_service is not None and not callable(
            getattr(run_history_service, "report_for_result", None)
        ):
            raise TypeError(
                "打开测试报告必须走历史运行服务的 report_for_result(result_id)"
            )
        super().__init__(parent)
        self.history = history
        self.chooser = chooser
        self.export_service = export_service
        self.run_history_service = run_history_service
        self.log_callback = log_callback or (lambda _message: None)
        self._report_available = False
        self._report_refresh_pending = False
        self._runner = BackgroundTaskRunner(self)
        self._generation = 0
        self._closed = False
        self._build_ui()

    # -- 只读视图（窗口与聊天上下文只通过这里读取） -------------------------

    @property
    def busy(self) -> bool:
        """是否仍有历史报告或导出任务等待 GUI 收尾。"""
        return self._runner.busy

    @property
    def loaded_result(self) -> MeasurementResult | None:
        loaded = self.history.loaded
        return None if loaded is None else loaded.result

    @property
    def loaded_result_id(self) -> str | None:
        """当前已加载结果在历史查询里的标识；未加载时为 ``None``。

        另存为只针对这个标识执行，页面不持有路径，也不猜“最新结果”。
        """
        loaded = self.history.loaded
        return None if loaded is None else loaded.result_id

    @property
    def loaded_data(self) -> dict[str, dict[str, Any]] | None:
        """按频率分组的绘图数据**副本**；聊天上下文只读使用，不会改动视图模型。"""
        loaded = self.history.loaded
        return None if loaded is None else loaded.series_snapshot()

    @property
    def loaded_result_type(self) -> str | None:
        loaded = self.history.loaded
        return None if loaded is None else loaded.kind

    @property
    def frequency_list(self) -> list[float]:
        loaded = self.history.loaded
        return [] if loaded is None else list(loaded.frequencies)

    @property
    def current_freq_index(self) -> int:
        return self.history.frequency_index

    @property
    def loaded_filename(self) -> str:
        loaded = self.history.loaded
        return "" if loaded is None else loaded.filename

    # -- 界面 ---------------------------------------------------------------

    def _build_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(12)

        # 可视化和三个测量页使用同一套“左控制面 + 右结果面”：切到 04 时不会突然
        # 从两栏控制台变成一张整宽表单。左栏只放浏览与导出动作，右侧整块留给图。
        # 宽度与三个测量页共用 theme 里的同一个固定值。
        left_panel = QWidget()
        left_panel.setFixedWidth(MEASUREMENT_LEFT_PANEL_WIDTH)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        controls = build_surface(CONTROL_SURFACE, title="结果浏览")
        control_layout = controls.layout()
        self.quick_actions = QuickHistoryActions(controls)
        self.quick_actions.adapter.action_requested.connect(self._on_quick_action)
        control_layout.addWidget(self.quick_actions)
        self.load_data_btn = self.quick_actions.action_proxy("loadHistory")
        self.open_report_button = self.quick_actions.action_proxy("openReport")
        self.save_as_button = self.quick_actions.action_proxy("saveAs")
        self.save_as_menu = _ExportMenuProxy()
        self.freq_prev_btn = self.quick_actions.action_proxy("previousFrequency")
        self.freq_label = self.quick_actions.action_proxy("frequencyLabel")
        self.freq_next_btn = self.quick_actions.action_proxy("nextFrequency")
        control_layout.addStretch(1)
        left_layout.addWidget(controls)
        left_layout.addStretch(1)
        layout.addWidget(left_panel)

        results = build_surface(RESULT_SURFACE, title="可视化结果")
        result_layout = results.layout()
        # 胶片条在图表上方：先看这条结果覆盖了哪些频点、当前在哪一个，再读曲线。
        # 左栏的上一个/下一个仍保留，用于逐点精调；两者共用同一份视图模型索引。
        self.frequency_filmstrip = FrequencyFilmstrip(results)
        self.frequency_filmstrip.frequency_selected.connect(self._select_frequency)
        result_layout.addWidget(self.frequency_filmstrip)
        # History is driven by user actions; coalesce in one event turn without
        # the realtime sampling delay used by the live chart.
        self.data_plot_widget = QuickPlotWidget(results, draw_interval_ms=0)
        result_layout.addWidget(self.data_plot_widget, 1)
        layout.addWidget(results, 1)
        self.control_panel = left_panel

    def _on_quick_action(self, action: str) -> None:
        if action == "load":
            self.load_test_data()
        elif action == "report":
            self.open_test_report()
        elif action == "json":
            self.export(ExportFormat.JSON)
        elif action == "csv":
            self.export(ExportFormat.CSV)
        elif action == "reportCopy":
            self.export(ExportFormat.REPORT)
        elif action == "previous":
            self.prev_frequency()
        elif action == "next":
            self.next_frequency()

    def _publish_quick_actions(self) -> None:
        loaded = self.history.loaded
        self.quick_actions.adapter.publish(
            loaded=loaded is not None,
            report_available=self._report_available,
            previous=self.history.has_previous,
            next_=self.history.has_next,
            frequency=(
                f"{self.history.current_frequency} GHz "
                f"({self.history.frequency_index + 1}/{self.history.frequency_count})"
                if loaded is not None else "未加载数据"
            ),
        )

    def _invalidate_tasks(self) -> None:
        self._runner.cancel()
        self._generation += 1
        self._set_actions_busy(self._runner.busy)

    def _set_actions_busy(self, busy: bool) -> None:
        """后台任务期间禁用报告/导出；频率浏览不受影响。"""
        self.save_as_button.setEnabled(
            not busy and self.history.loaded is not None
        )
        self.open_report_button.setEnabled(
            not busy and self._report_available and self.history.loaded is not None
        )

    def _task_finished(self) -> None:
        if not self._closed:
            self._set_actions_busy(False)
            self._consume_pending_report_refresh()

    def _consume_pending_report_refresh(self) -> None:
        """runner 已释放当前任务；合并等待中的请求并只刷新当前结果状态。"""
        if self._closed or not self._report_refresh_pending:
            return
        self._report_refresh_pending = False
        self._refresh_report_button()

    def _refresh_report_button(self) -> ResultReportLocation | None:
        """后台定位当前结果的报告；GUI 只应用匹配身份的状态。"""
        loaded = self.history.loaded
        if self._closed:
            return None
        if self._runner.busy:
            self._report_refresh_pending = True
            self._set_actions_busy(True)
            return None
        self._report_refresh_pending = False
        self.open_report_button.setEnabled(False)
        if loaded is None:
            self._report_available = False
            self.open_report_button.setToolTip(_REPORT_HINT_UNLOADED)
            self._publish_quick_actions()
            return None
        if self.run_history_service is None:
            self._report_available = False
            self.open_report_button.setToolTip(_REPORT_HINT_NO_SERVICE)
            self._publish_quick_actions()
            return None
        service = self.run_history_service
        self.open_report_button.setToolTip("正在定位测试报告…")
        self._submit_report_refresh()
        return None

    def _submit_report_refresh(self) -> None:
        loaded = self.history.loaded
        service = self.run_history_service
        if loaded is None or service is None:
            return
        self._submit_report(
            loaded,
            service,
            lambda result_id, report: self._report_result(result_id, report, None),
            lambda result_id, error: self._report_result(result_id, None, error),
        )

    def _submit_report(self, loaded, service, on_success, on_error) -> bool:
        """三条报告链共用的后台定位入口；worker 只接收冻结的标识与服务。"""
        if (self._closed or self._runner.busy or self.history.loaded is not loaded
                or self.run_history_service is not service):
            return False
        result_id = loaded.result_id
        generation = self._generation
        self._report_refresh_pending = False
        self._report_available = False
        self._set_actions_busy(True)
        submitted = self._runner.submit(
            lambda: service.report_for_result(result_id),
            lambda value: self._deliver_report_result(
                generation, loaded, service, result_id, on_success, value
            ),
            lambda error: self._deliver_report_result(
                generation, loaded, service, result_id, on_error, error
            ),
            self._task_finished,
        )
        if submitted is None:
            self._set_actions_busy(self._runner.busy)
            return False
        return True

    def _deliver_report_result(
        self, generation, loaded, service, result_id, callback, value
    ) -> None:
        if (self._is_current_task(generation, loaded, service)
                and loaded.result_id == result_id):
            callback(result_id, value)

    def _report_result(self, result_id, report, error):
        self._apply_report_state(report, error, result_id)

    def _is_current_task(self, generation, loaded, service=None):
        if self._closed or generation != self._generation or self.history.loaded is not loaded:
            return False
        return service is None or self.run_history_service is service

    def _apply_report_state(self, report, error=None, result_id=None):
        self._report_available = False
        self._set_actions_busy(self._runner.busy)
        if error is not None:
            self.open_report_button.setToolTip(f"无法定位测试报告: {error}")
        elif (not isinstance(report, ResultReportLocation)
                or self.history.loaded is None
                or report.result_id != self.history.loaded.result_id
                or (result_id is not None and report.result_id != result_id)):
            self.open_report_button.setToolTip("无法定位测试报告: 报告定位未返回当前结果的位置")
        elif report.state is ResultReportState.AVAILABLE and report.location:
            self._report_available = True
            self._set_actions_busy(self._runner.busy)
            self.open_report_button.setToolTip(_REPORT_HINT_READY)
        else:
            self.open_report_button.setToolTip(report.reason or _REPORT_HINT_NO_REPORT)
        self._publish_quick_actions()

    def on_activated(self):
        """页面可见时重新校验报告可用性：报告可能在后台补生成或由外部工具更新。"""
        if not self._closed:
            self._publish_quick_actions()
            self._refresh_report_button()

    def _log(self, message: str):
        self.log_callback(message)

    def _set_empty_state(self, message: str):
        self._invalidate_tasks()
        self.history.clear()
        # 绘图控件拥有背景缓存与艺术家，直接清空 axes 会让缓存与数据脱节；
        # 这里统一走控件入口：清数据、目标带与视窗，回到“等待数据”。
        self.data_plot_widget.clear_plots()
        self.frequency_filmstrip.clear()
        self.freq_label.setText(message)
        self.freq_prev_btn.setEnabled(False)
        self.freq_next_btn.setEnabled(False)
        self.save_as_button.setEnabled(False)
        self.open_report_button.setEnabled(False)
        self.open_report_button.setToolTip(_REPORT_HINT_UNLOADED)
        self._publish_quick_actions()

    # -- 用户动作 -----------------------------------------------------------

    def load_test_data(self):
        """通过历史结果对话框选择并加载一条历史结果。"""
        if self._closed:
            return False
        try:
            loaded = self._choose_result()
            if loaded is None:
                return False
            self._invalidate_tasks()
            view = self.history.show(loaded)
            self._sync_plot_panels(view)
            self.data_plot_widget.clear_plots()
            self.update_frequency_display()
            self.display_current_frequency_data()
            self.save_as_button.setEnabled(True)
            self._publish_quick_actions()
            self._refresh_report_button()
            self._log(
                f"已加载{view.label}数据: {view.filename}（结果 {view.result_id}）"
            )
            return True
        except Exception as error:
            self._log(f"数据加载失败: {error}")
            self._set_empty_state("数据加载失败")
            return False

    def _sync_plot_panels(self, view) -> None:
        """按结果类型选择面板：驱动映射没有效率与 DC 功耗数据，只画两张图。"""
        if isinstance(view.result, CableLossMeasurementResult):
            panels = CABLE_LOSS_PANELS
        else:
            panels = ALL_PANELS if view.result.is_amplifier else DRIVER_MAPPING_PANELS
        set_panels = getattr(self.data_plot_widget, "set_panels", None)
        if set_panels is not None:
            set_panels(panels)

    def _choose_result(self):
        """返回用户选中的历史结果；测试可注入 ``chooser`` 代替真实对话框。"""
        if self.chooser is not None:
            return self.chooser()
        dialog = HistoryResultDialog(
            self.history,
            log_callback=self.log_callback,
            parent=self,
        )
        if dialog.exec() != QDialog.Accepted:
            return None
        return dialog.loaded_result

    def open_test_report(self) -> bool:
        """打开当前加载结果所属运行归档的最终测试报告。

        点击时重新向应用层定位一次，避免报告在别处被删除后仍按旧状态打开；页面不解析
        结果标识、不判断文件类型，也不拼接报告路径。
        """
        loaded = self.history.loaded
        if loaded is None:
            QMessageBox.warning(self, "打开测试报告", _REPORT_HINT_UNLOADED)
            return False
        if self.run_history_service is None:
            QMessageBox.warning(self, "打开测试报告", _REPORT_HINT_NO_SERVICE)
            return False
        if self._closed or self._runner.busy:
            return False
        service = self.run_history_service
        self._submit_report(
            loaded,
            service,
            self._open_report_result,
            self._open_report_error,
        )
        return False

    def _open_report_result(self, result_id, report):
        if (not isinstance(report, ResultReportLocation)
                or report.result_id != result_id):
            self._log("无法定位测试报告: 报告定位未返回当前结果的位置")
            QMessageBox.warning(self, "无法打开", "报告定位未返回当前结果的位置")
            return
        if report.state is not ResultReportState.AVAILABLE or not report.location:
            message = report.reason or _REPORT_HINT_NO_REPORT
            self._log(f"无法打开测试报告: {message}")
            self._apply_report_state(report, result_id=result_id)
            QMessageBox.warning(self, "无法打开", message)
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(report.location)):
            self._log(f"系统无法打开测试报告: {report.location}")
            QMessageBox.warning(
                self, "无法打开", f"系统无法打开测试报告: {report.location}"
            )
            return
        self._apply_report_state(report, result_id=result_id)
        self._log(f"已打开测试报告: {report.location}")

    def _open_report_error(self, result_id, error):
        self._log(f"无法定位测试报告: {error}")
        self._report_available = False
        self.open_report_button.setEnabled(False)
        self.open_report_button.setToolTip(f"无法定位测试报告: {error}")
        self._publish_quick_actions()
        QMessageBox.warning(self, "无法打开", f"无法定位测试报告: {error}")

    def update_frequency_display(self):
        frequency = self.history.current_frequency
        if frequency is None:
            self.freq_label.setText("未加载数据")
            self.freq_prev_btn.setEnabled(False)
            self.freq_next_btn.setEnabled(False)
            self.frequency_filmstrip.clear()
            self._publish_quick_actions()
            return
        self.freq_label.setText(
            f"{frequency} GHz ({self.history.frequency_index + 1}/{self.history.frequency_count})"
        )
        self.freq_prev_btn.setEnabled(self.history.has_previous)
        self.freq_next_btn.setEnabled(self.history.has_next)
        loaded = self.history.loaded
        self.frequency_filmstrip.set_frequencies(
            loaded.frequencies if loaded is not None else (),
            self.history.frequency_index,
        )
        self._publish_quick_actions()

    def display_current_frequency_data(self):
        loaded = self.history.loaded
        if loaded is None:
            return
        record = loaded.plot_record(self.history.frequency_index)
        if record is None:
            return
        self.data_plot_widget.set_target_bands(
            self._target_bands_for_current_frequency()
        )
        self.data_plot_widget.update_plot(record)
        self._log(f"显示频率 {record['frequency']} GHz 的数据")
        self._publish_quick_actions()

    def _target_bands_for_current_frequency(self) -> tuple[PlotTargetBand, ...]:
        """当前频点结果自带压缩目标时，在增益图画出目标增益带。

        目标值只来自结果 DTO 自己的 ``small_signal_gain_db`` 与 ``compression_type``：
        目标增益 = 小信号增益 − 压缩量。没有这两项、或类型不认识时明确不画，
        不按配置猜测，也不把目标带当成合格/不合格判定。
        """
        loaded = self.history.loaded
        if loaded is None:
            return ()
        return compression_target_bands(*loaded.compression_target_at(self.history.frequency_index))

    def prev_frequency(self):
        if self.history.previous_frequency():
            self.update_frequency_display()
            self.display_current_frequency_data()

    def next_frequency(self):
        if self.history.next_frequency():
            self.update_frequency_display()
            self.display_current_frequency_data()

    def _select_frequency(self, frequency):
        """胶片条点击：按频率找到索引，切换后刷新标签与曲线。"""
        loaded = self.history.loaded
        if loaded is None:
            return
        try:
            index = list(loaded.frequencies).index(float(frequency))
        except (TypeError, ValueError):
            return
        if not self.history.select_frequency(index):
            return
        self.update_frequency_display()
        self.display_current_frequency_data()

    def export(self, export_format: ExportFormat):
        """按选定格式另存**当前已加载**的历史结果；页面只构造导出请求。

        导出规则只在应用层：页面只描述“哪一条结果、哪种格式、目标文件是什么”，由导出
        用例核对结果是否在历史列表中、格式是否适用，并返回实际产物位置。未加载结果时
        不再回退到“最新结果”，否则来源无法追溯到明确的运行与结果标识。
        """
        loaded = self.history.loaded
        if loaded is None:
            QMessageBox.warning(
                self, "另存为", "请先加载要另存的历史结果，再执行另存为"
            )
            return False
        if self.export_service is None:
            QMessageBox.warning(self, "另存为", "未配置导出服务")
            return False
        if self._closed or self._runner.busy:
            return False
        service = self.export_service
        generation = self._generation
        target = None
        if export_format.needs_target:
            target, _ = QFileDialog.getSaveFileName(
                self,
                _save_dialog_title(export_format),
                _suggested_filename(loaded.filename, export_format.suffix),
                _EXPORT_FILTERS[export_format],
            )
            if not target:
                return False
        if (self._closed or generation != self._generation or self.history.loaded is not loaded
                or self.export_service is not service or self._runner.busy):
            return False
        request = ExportRequest(
            result_id=loaded.result_id,
            format=export_format,
            target=target,
        )
        self._set_actions_busy(True)
        submitted = self._runner.submit(
            lambda: service.execute(request),
            lambda outcome: self._export_succeeded(generation, loaded, service, request, outcome),
            lambda error: self._export_failed(generation, loaded, service, request, error),
            self._task_finished,
        )
        if submitted is None:
            self._set_actions_busy(self._runner.busy)
        return False

    def _export_current(self, generation, loaded, service, request):
        return (not self._closed and generation == self._generation
                and self.history.loaded is loaded and self.export_service is service)

    def _export_succeeded(self, generation, loaded, service, request, outcome):
        if not self._export_current(generation, loaded, service, request):
            return
        try:
            if outcome.format is not request.format:
                raise TypeError(
                    f"导出服务返回了 {outcome.format.label} 结果，"
                    f"请求的是 {request.format.label}"
                )
            if outcome.result_id != request.result_id:
                raise TypeError("导出服务返回了其他结果的数据")
            message = self._success_message(outcome)
        except (TypeError, ValueError, AttributeError) as error:
            # 只兜住结构化导出结果的契约违例，不吞掉其他编程错误。
            self._log(f"{_save_action_text(request.format)}失败: {error}")
            QMessageBox.warning(self, "另存为失败", str(error))
            return
        self._log(message)
        QMessageBox.information(self, "另存为成功", message)

    def _export_failed(self, generation, loaded, service, request, error):
        if not self._export_current(generation, loaded, service, request):
            return
        self._log(f"{_save_action_text(request.format)}失败: {error}")
        QMessageBox.warning(self, "另存为失败", str(error))

    def close(self) -> bool:
        """公开关窗入口：有界等待历史任务，超时保留引用供重试。"""
        self._report_refresh_pending = False
        if self._runner.busy:
            self._set_actions_busy(True)
        if not self._runner.shutdown():
            return False
        self._closed = True
        return True

    @staticmethod
    def _success_message(outcome: ExportOutcome) -> str:
        """把结构化导出结果写成用户可见文案。"""
        if not isinstance(outcome, ExportOutcome):
            raise TypeError("导出服务必须返回 ExportOutcome")
        if outcome.format is ExportFormat.REPORT:
            return f"测试报告副本已生成: {outcome.artifact_path}"
        if outcome.format is ExportFormat.JSON:
            return f"结果已另存为: {outcome.artifact_path}"
        return f"CSV 已另存为: {outcome.artifact_path}"
