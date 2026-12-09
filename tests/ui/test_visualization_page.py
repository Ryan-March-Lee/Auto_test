"""步骤 8：可视化页浏览历史结果，并只对已加载结果执行“另存为”。

覆盖：

- “另存为”只针对**当前已加载结果**：页面提交 ``ExportRequest``（JSON/CSV/测试报告由
  菜单选择），来源是已加载结果的历史标识，不再回退到“最新结果”；
- 未加载结果、未装配导出用例、导出用例拒绝（例如非主功放结果）都明确提示并返回失败，
  页面自己不再比较结果类型、也不再拼接报告规则；
- 加载、频率浏览与绘图仍按视图模型工作，加载失败回到空状态并禁用“另存为”。
"""

import os
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from application.dto import (
    AmplifierFrequencyResult,
    AmplifierMeasurementResult,
    CableLossMeasurementResult,
    CableLossRow,
    DriverMappingRawPoint,
    DriverPowerMappingMeasurementResult,
)
from application.dto.export_requests import ExportFormat, ExportOutcome
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto
from PySide6.QtCore import QElapsedTimer
from PySide6.QtWidgets import QDialog, QFrame
from presentation.qt.history_view_model import HistoryViewModel
from presentation.qt.realtime_plot import ALL_PANELS, CABLE_LOSS_PANELS, DRIVER_MAPPING_PANELS
from presentation.qt.visualization_page import VisualizationPage
from tests.support.background_task_controls import (
    BlockingTaskControls,
    GuiHeartbeat,
    pump_until,
)
from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes


def _wait_until(predicate, timeout_ms=3000):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    timer = QElapsedTimer()
    timer.start()
    while not predicate() and timer.elapsed() < timeout_ms:
        app.processEvents()
        threading.Event().wait(1)
    return predicate()


RUN_ID = "20261028T010203Z_abcdef12"
RESULT_ID = f"run::{RUN_ID}::results/amplifier_measurement.json"


def _amplifier_result() -> AmplifierMeasurementResult:
    return AmplifierMeasurementResult(
        run_id=RUN_ID,
        frequencies=(
            AmplifierFrequencyResult(
                frequency_ghz="4.8",
                sweep_data={"input_power_dut": [-20.0], "output_power_dut": [-9.0]},
            ),
            AmplifierFrequencyResult(
                frequency_ghz="5.2",
                sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]},
            ),
        ),
    )


def _driver_result() -> DriverPowerMappingMeasurementResult:
    return DriverPowerMappingMeasurementResult(
        run_id=RUN_ID,
        raw_points=(
            DriverMappingRawPoint(
                frequency_ghz="4.8", source_power_dbm=-20.0, driver_output_power_dbm=-10.0
            ),
        ),
    )


def _amplifier_dto(result_id: str = RESULT_ID) -> LoadedResultDto:
    return LoadedResultDto(result_id, "amplifier_measurement.json", _amplifier_result())


class _FakeQuery:
    """可视化页不按列表/标识读取结果，只通过 ``chooser`` 得到已加载 DTO。"""

    def list_results(self):  # pragma: no cover - 页面不读列表
        raise AssertionError("可视化页不读历史列表")

    def load(self, result_id):  # pragma: no cover - 页面不按标识读取
        raise AssertionError("可视化页不按标识读取结果")

    def read_bytes(self, result_id):  # pragma: no cover
        raise AssertionError("可视化页不逐字节读取结果")


class _RecordingExport:
    """记录导出请求；按需返回结构化结果或抛出导出用例的错误。"""

    def __init__(self, *, outcome=None, error=None):
        self.outcome = outcome
        self.error = error
        self.requests: list[object] = []

    def execute(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.outcome


class _RecordingReportLocation:
    """记录报告定位请求；按需返回结构化状态或抛出定位错误。"""

    def __init__(self, report=None, *, error=None):
        self.report = report
        self.error = error
        self.result_ids: list[str] = []

    def report_for_result(self, result_id):
        self.result_ids.append(result_id)
        if self.error is not None:
            raise self.error
        return self.report


class _BlockingExport(_RecordingExport):
    def __init__(self):
        super().__init__(outcome=ExportOutcome(
            RESULT_ID, ExportFormat.REPORT, "amplifier_measurement.json", "report.html"))
        self.controls = BlockingTaskControls()
        self.worker_threads = []

    def execute(self, request):
        self.worker_threads.append(threading.current_thread())
        self.controls()
        return super().execute(request)


class _BlockingReportLocation(_RecordingReportLocation):
    def __init__(self, report):
        super().__init__(report)
        self.controls = BlockingTaskControls()
        self.worker_threads = []

    def report_for_result(self, result_id):
        self.worker_threads.append(threading.current_thread())
        self.controls()
        return super().report_for_result(result_id)


class VisualizationPageTests(unittest.TestCase):
    def setUp(self):
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        # 离屏环境下模态对话框会永久阻塞：统一替身并记录调用。
        for name in ("warning", "information", "critical"):
            patcher = patch(f"presentation.qt.visualization_page.QMessageBox.{name}")
            setattr(self, f"{name}_dialog", patcher.start())
            self.addCleanup(patcher.stop)
        self.logs: list[str] = []

    def _page(
        self, *, chooser=None, export_service=None, run_history_service=None
    ) -> VisualizationPage:
        page = VisualizationPage(
            history=HistoryViewModel(_FakeQuery()),
            chooser=chooser,
            export_service=export_service,
            run_history_service=run_history_service,
            log_callback=self.logs.append,
        )
        self.addCleanup(destroy_widgets, page)
        return page

    def _page_with_loaded_result(
        self, export_service, *, run_history_service=None
    ) -> VisualizationPage:
        page = self._page(
            chooser=lambda: _amplifier_dto(),
            export_service=export_service,
            run_history_service=run_history_service,
        )
        self.assertTrue(page.load_test_data())
        self.assertTrue(_wait_until(lambda: not page._runner.busy))
        return page

    # -- 布局：与三个测量页共用“控制面 + 结果面” -----------------------------

    def test_page_uses_the_shared_measurement_surfaces(self):
        page = self._page()

        control = page.findChild(QFrame, "measurementSurface")
        result = page.findChild(QFrame, "measurementResultSurface")

        self.assertIsNotNone(control)
        self.assertIsNotNone(result)
        self.assertIs(page.data_plot_widget.parentWidget(), result)

    def test_filmstrip_shows_loaded_frequencies_and_selects_on_click(self):
        page = self._page_with_loaded_result(None)
        strip = page.frequency_filmstrip

        self.assertFalse(strip.isHidden())
        self.assertEqual(strip.frequencies(), (4.8, 5.2))
        self.assertEqual(strip.current_index(), 0)

        strip.chips()[1].click()

        self.assertEqual(page.history.frequency_index, 1)
        self.assertEqual(page.freq_label.text(), "5.2 GHz (2/2)")

    def test_compression_target_draws_a_gain_band_only_when_the_result_has_it(self):
        result = AmplifierMeasurementResult(
            run_id=RUN_ID,
            frequencies=(
                AmplifierFrequencyResult(
                    frequency_ghz="4.8",
                    compression_type="3dB",
                    small_signal_gain_db=30.0,
                    sweep_data={
                        "input_power_dut": [-20.0, -10.0],
                        "output_power_dut": [-9.0, 1.0],
                        "gain": [30.0, 27.0],
                    },
                ),
                AmplifierFrequencyResult(
                    frequency_ghz="5.2",
                    sweep_data={
                        "input_power_dut": [-20.0, -10.0],
                        "output_power_dut": [-9.0, 1.0],
                        "gain": [30.0, 27.0],
                    },
                ),
            ),
        )
        page = self._page(
            chooser=lambda: LoadedResultDto(
                "run::r::amplifier.json", "amplifier.json", result
            )
        )
        self.assertTrue(page.load_test_data())

        bands = page.data_plot_widget.target_bands()
        self.assertEqual(len(bands), 1)
        self.assertEqual(bands[0].panel, 1)
        self.assertAlmostEqual(bands[0].low, 26.9)
        self.assertAlmostEqual(bands[0].high, 27.1)
        self.assertIn("3dB", bands[0].label)

        page.frequency_filmstrip.chips()[1].click()
        self.assertEqual(page.data_plot_widget.target_bands(), ())

        page.frequency_filmstrip.chips()[0].click()
        self.assertEqual(len(page.data_plot_widget.target_bands()), 1)

    def test_plot_panels_follow_the_loaded_result_kind(self):
        """驱动映射历史结果只画两张图；功放结果仍保留效率与 DC 功耗。"""
        amplifier_page = self._page(chooser=lambda: _amplifier_dto())
        self.assertTrue(amplifier_page.load_test_data())
        self.assertEqual(amplifier_page.data_plot_widget.panel_keys(), ALL_PANELS)

        driver_page = self._page(
            chooser=lambda: LoadedResultDto(
                RESULT_ID, "driver_mapping.json", _driver_result()
            )
        )
        self.assertTrue(driver_page.load_test_data())
        self.assertEqual(
            driver_page.data_plot_widget.panel_keys(), DRIVER_MAPPING_PANELS
        )
        self.assertEqual(len(driver_page.data_plot_widget.figure.axes), 2)

    def test_historical_cable_curves_keep_all_points_and_mark_the_selection(self):
        result = CableLossMeasurementResult(run_id=RUN_ID, points=(
            CableLossRow("3500 MHz", {"cable1": 2.0, "cable4": 4.0}),
            CableLossRow("2.40", {"cable1": 1.0}),
        ))
        page = self._page(chooser=lambda: LoadedResultDto(RESULT_ID, "cable.json", result))
        page.resize(1100, 650)
        page.show()
        self.assertTrue(page.load_test_data())
        plot = page.data_plot_widget
        plot.flush_pending()
        self.assertEqual(plot.panel_keys(), CABLE_LOSS_PANELS)
        self.assertEqual(list(plot.ax1.lines[0].get_xdata()), [2.4, 3.5])
        self.assertEqual(list(plot.ax1.lines[0].get_ydata()), [1.0, 2.0])
        self.assertEqual(list(plot.ax1.lines[1].get_xdata()), [2.4])
        self.assertFalse(plot.ax4.lines[1].get_visible())
        page.freq_next_btn.click()
        plot.flush_pending()
        self.assertEqual(list(plot.ax4.lines[1].get_ydata()), [4.0])
        self.assertEqual(plot.target_bands(), ())

    # -- 另存为：只针对已加载结果 -------------------------------------------

    def test_save_as_menu_offers_json_csv_and_report(self):
        """三个格式合并进一个“另存为”入口，不再保留独立报告按钮。"""
        page = self._page()

        self.assertEqual(page.save_as_button.text(), "另存为…")
        self.assertEqual(
            [action.text() for action in page.save_as_menu.actions()],
            ["JSON…", "CSV…", "测试报告…"],
        )
        self.assertFalse(page.save_as_button.isEnabled())

    def test_report_requests_the_loaded_result_from_the_export_use_case(self):
        export = _RecordingExport(
            outcome=ExportOutcome(
                result_id=RESULT_ID,
                format=ExportFormat.REPORT,
                filename="amplifier_measurement.json",
                artifact_path="test_results/report-abc/report.html",
            )
        )
        page = self._page_with_loaded_result(export)

        self.assertFalse(page.export(ExportFormat.REPORT))
        self.assertTrue(_wait_until(lambda: not page._runner.busy))

        request = export.requests[0]
        self.assertEqual(request.result_id, RESULT_ID)
        self.assertIs(request.format, ExportFormat.REPORT)
        self.assertIsNone(request.target)
        message = self.information_dialog.call_args.args[2]
        self.assertIn("report.html", message)

    def test_json_save_as_uses_the_loaded_filename_as_default(self):
        export = _RecordingExport(
            outcome=ExportOutcome(
                result_id=RESULT_ID,
                format=ExportFormat.JSON,
                filename="amplifier_measurement.json",
                artifact_path="copy.json",
            )
        )
        page = self._page_with_loaded_result(export)

        with patch(
            "presentation.qt.visualization_page.QFileDialog.getSaveFileName",
            return_value=("copy.json", "JSON files (*.json)"),
        ) as dialog:
            self.assertFalse(page.export(ExportFormat.JSON))
            self.assertTrue(_wait_until(lambda: not page._runner.busy))

        self.assertEqual(dialog.call_args.args[2], "amplifier_measurement.json")
        self.assertEqual(export.requests[0].target, "copy.json")
        self.assertIs(export.requests[0].format, ExportFormat.JSON)

    def test_csv_save_as_requests_a_csv_target(self):
        export = _RecordingExport(
            outcome=ExportOutcome(
                result_id=RESULT_ID,
                format=ExportFormat.CSV,
                filename="amplifier_measurement.json",
                artifact_path="copy.csv",
            )
        )
        page = self._page_with_loaded_result(export)

        with patch(
            "presentation.qt.visualization_page.QFileDialog.getSaveFileName",
            return_value=("copy.csv", "CSV files (*.csv)"),
        ) as dialog:
            self.assertFalse(page.export(ExportFormat.CSV))
            self.assertTrue(_wait_until(lambda: not page._runner.busy))

        self.assertEqual(dialog.call_args.args[2], "amplifier_measurement.csv")
        self.assertEqual(export.requests[0].target, "copy.csv")

    def test_cancelled_save_dialog_does_not_execute_the_export(self):
        export = _RecordingExport(outcome=None)
        page = self._page_with_loaded_result(export)

        with patch(
            "presentation.qt.visualization_page.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ):
            self.assertFalse(page.export(ExportFormat.JSON))

        self.assertEqual(export.requests, [])
        self.warning_dialog.assert_not_called()

    def test_save_as_without_a_loaded_result_never_falls_back_to_the_latest_result(self):
        export = _RecordingExport(outcome=None)
        page = self._page(export_service=export)

        self.assertFalse(page.save_as_button.isEnabled())
        self.assertFalse(page.export(ExportFormat.REPORT))

        self.assertEqual(export.requests, [])
        self.warning_dialog.assert_called_once()
        self.assertIn("先加载", self.warning_dialog.call_args.args[2])
        self.assertIsNone(page.loaded_result_id)

    def test_save_as_without_an_export_service_is_refused(self):
        page = self._page_with_loaded_result(None)

        self.assertFalse(page.export(ExportFormat.REPORT))

        self.warning_dialog.assert_called_once()
        self.assertIn("未配置导出服务", self.warning_dialog.call_args.args[2])

    def test_export_refusal_is_surfaced_without_page_level_report_rules(self):
        """非主功放结果由导出用例拒绝；页面只转述原因，不自己判断类型。"""
        page = self._page(
            chooser=lambda: LoadedResultDto(
                RESULT_ID, "driver_mapping.json", _driver_result()
            ),
            export_service=_RecordingExport(
                error=ValueError("只有功放测试结果支持 测试报告 导出")
            ),
        )
        self.assertTrue(page.load_test_data())

        self.assertFalse(page.export(ExportFormat.REPORT))
        self.assertTrue(_wait_until(lambda: not page._runner.busy))

        self.assertEqual(page.loaded_result_id, RESULT_ID)
        self.warning_dialog.assert_called_once()
        self.assertIn("只有功放测试结果支持", self.warning_dialog.call_args.args[2])
        self.assertTrue(any("测试报告副本生成失败" in line for line in self.logs))

    def test_mismatched_export_outcome_is_not_reported_as_success(self):
        export = _RecordingExport(
            outcome=ExportOutcome(
                result_id=RESULT_ID,
                format=ExportFormat.CSV,
                filename="amplifier_measurement.json",
                artifact_path="somewhere/full_sweep_data.csv",
            )
        )
        page = self._page_with_loaded_result(export)

        self.assertFalse(page.export(ExportFormat.REPORT))
        self.assertTrue(_wait_until(lambda: not page._runner.busy))

        self.information_dialog.assert_not_called()
        self.warning_dialog.assert_called_once()

    # -- 打开归档的最终报告 -------------------------------------------------

    def test_report_button_starts_disabled_before_loading(self):
        service = _RecordingReportLocation(
            ResultReportLocation(
                RESULT_ID,
                ResultReportState.AVAILABLE,
                location="reports/amplifier_report.html",
            )
        )
        page = self._page(run_history_service=service)

        self.assertFalse(page.open_report_button.isEnabled())
        self.assertEqual(page.open_report_button.toolTip(), "请先加载一条历史结果")
        self.assertEqual(service.result_ids, [])

    def test_report_button_enables_for_the_loaded_amplifier_result(self):
        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/amplifier_report.html",
        )
        service = _RecordingReportLocation(report)
        page = self._page_with_loaded_result(None, run_history_service=service)

        self.assertTrue(page.open_report_button.isEnabled())
        self.assertEqual(service.result_ids, [RESULT_ID])

    def test_report_button_stays_disabled_when_the_result_has_no_report(self):
        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.NOT_APPLICABLE,
            reason="只有主功放测试结果会生成测试报告",
        )
        service = _RecordingReportLocation(report)
        page = self._page_with_loaded_result(None, run_history_service=service)

        self.assertFalse(page.open_report_button.isEnabled())
        self.assertIn("主功放", page.open_report_button.toolTip())

    def test_open_report_opens_the_location_from_the_application_layer(self):
        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/run/artifacts/amplifier_report.html",
        )
        page = self._page_with_loaded_result(
            None, run_history_service=_RecordingReportLocation(report)
        )

        with patch(
            "presentation.qt.visualization_page.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            self.assertFalse(page.open_test_report())
            self.assertTrue(_wait_until(lambda: not page._runner.busy))

        self.assertEqual(
            open_url.call_args.args[0].toLocalFile(),
            "reports/run/artifacts/amplifier_report.html",
        )
        self.assertTrue(any("已打开测试报告" in line for line in self.logs))

    @patch("presentation.qt.visualization_page.QDesktopServices.openUrl", return_value=True)
    def test_all_report_chains_run_in_background_and_reject_duplicate_clicks(self, open_url):
        from PySide6.QtCore import QThread

        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/amplifier_report.html",
        )
        service = _BlockingReportLocation(report)
        service.controls.unblock()
        page = self._page(chooser=lambda: _amplifier_dto(), run_history_service=service)

        # 加载后刷新、页面激活、点击打开三条链都走真实 QThread。
        for action in (page.load_test_data, page.on_activated, page.open_test_report):
            with self.subTest(action=action.__name__):
                service.controls = BlockingTaskControls()
                action()
                self.assertTrue(service.controls.wait_started(1000))
                self.assertIsNot(service.worker_threads[-1], QThread.currentThread())
                self.assertFalse(page.open_report_button.isEnabled())
                self.assertFalse(page.save_as_button.isEnabled())
                with GuiHeartbeat() as heartbeat:
                    previous = heartbeat.ticks
                    self.assertTrue(heartbeat.wait_for_tick(previous, timeout_ms=1000))
                before = len(service.result_ids)
                self.assertFalse(page.open_test_report())
                self.assertFalse(page.on_activated())
                self.assertEqual(len(service.result_ids), before)
                page.on_activated()
                service.controls.unblock()
                self.assertTrue(pump_until(lambda: not page._runner.busy))

        self.assertEqual(service.result_ids, [RESULT_ID] * 6)
        open_url.assert_called_once()

    def test_open_report_from_replaced_result_never_opens_the_old_location(self):
        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/old-report.html",
        )
        new_result_id = "run::new::result.json"
        new_report = ResultReportLocation(
            new_result_id,
            ResultReportState.AVAILABLE,
            location="reports/new-report.html",
        )
        reports = {RESULT_ID: report, new_result_id: new_report}

        class PerResultReports(_BlockingReportLocation):
            def report_for_result(self, result_id):
                self.controls()
                self.result_ids.append(result_id)
                return reports[result_id]

        service = PerResultReports(report)
        service.controls.unblock()
        page = self._page_with_loaded_result(None, run_history_service=service)
        service.controls = BlockingTaskControls()

        with patch(
            "presentation.qt.visualization_page.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            self.assertFalse(page.open_test_report())
            self.assertTrue(service.controls.wait_started(1000))
            page.chooser = lambda: _amplifier_dto(new_result_id)
            self.assertTrue(page.load_test_data())
            # 新结果的后台刷新被旧任务占用；释放旧任务后不得打开旧报告，
            # 但必须补做一次仅针对新结果的状态刷新。
            service.controls.unblock()
            self.assertTrue(pump_until(lambda: not page._runner.busy))
            self.assertTrue(pump_until(
                lambda: not page._report_refresh_pending
            ))

        open_url.assert_not_called()
        self.warning_dialog.assert_not_called()
        self.assertEqual(service.result_ids, [RESULT_ID, RESULT_ID, new_result_id])
        self.assertTrue(page.open_report_button.isEnabled())
        self.assertEqual(page.open_report_button.toolTip(), "打开这次运行归档的最终报告")

    def test_pending_report_refresh_waits_for_export_then_stops_on_close(self):
        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/amplifier_report.html",
        )
        service = _BlockingReportLocation(report)
        service.controls.unblock()
        export = _RecordingExport(outcome=ExportOutcome(
            RESULT_ID, ExportFormat.REPORT, "amplifier.json", "report.html"
        ))
        page = self._page_with_loaded_result(export, run_history_service=service)
        self.assertEqual(service.result_ids, [RESULT_ID])
        export.execute = lambda request: (
            export.controls(),
            export.outcome,
        )[1]
        export.controls = BlockingTaskControls()
        page.export(ExportFormat.REPORT)
        self.assertTrue(export.controls.wait_started(1000))

        page.on_activated()
        page.on_activated()
        self.assertEqual(service.result_ids, [RESULT_ID])
        export.controls.unblock()
        self.assertTrue(pump_until(lambda: not page._runner.busy))
        self.assertEqual(service.result_ids, [RESULT_ID, RESULT_ID])

        export.controls = BlockingTaskControls()
        page.export(ExportFormat.REPORT)
        self.assertTrue(export.controls.wait_started(1000))
        page.on_activated()
        self.assertFalse(page.close())
        self.assertFalse(page._closed)
        thread = page._runner._thread
        export.controls.unblock()
        self.assertTrue(pump_until(lambda: not thread.isRunning()))
        self.assertTrue(page.close())
        self.assertTrue(page._closed)
        self.assertTrue(pump_until(lambda: not page._runner.busy))
        self.assertEqual(service.result_ids, [RESULT_ID, RESULT_ID])

    def test_report_close_timeout_is_retryable_and_drops_late_callbacks(self):
        service = _BlockingReportLocation(ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/amplifier_report.html",
        ))
        service.controls.unblock()
        page = self._page_with_loaded_result(None, run_history_service=service)
        service.controls = BlockingTaskControls()
        page.open_test_report()
        self.assertTrue(service.controls.wait_started(1000))

        self.assertFalse(page.close())
        self.assertFalse(page._closed)
        service.controls.unblock()
        self.assertTrue(pump_until(lambda: not page._runner._thread.isRunning()))
        with patch(
            "presentation.qt.visualization_page.QDesktopServices.openUrl"
        ) as open_url:
            self.assertTrue(page.close())
            self.assertTrue(page._closed)
            self.app.processEvents()
        open_url.assert_not_called()
        self.warning_dialog.assert_not_called()

    def test_closed_page_is_actually_destroyed(self):
        from shiboken6 import isValid

        page = self._page()
        self.assertTrue(page.close())
        page.deleteLater()
        flush_deferred_deletes()
        self.assertFalse(isValid(page))

    def test_open_report_warns_and_disables_when_the_report_is_missing(self):
        report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.MISSING,
            reason="该运行的报告未生成或文件缺失，可用“另存为 → 测试报告…”生成副本",
        )
        page = self._page_with_loaded_result(
            None, run_history_service=_RecordingReportLocation(report)
        )

        self.assertFalse(page.open_test_report())
        self.assertTrue(_wait_until(lambda: not page._runner.busy))
        self.warning_dialog.assert_called_once()
        self.assertIn("另存为", self.warning_dialog.call_args.args[2])
        self.assertFalse(page.open_report_button.isEnabled())

    def test_open_report_without_a_loaded_result_warns(self):
        page = self._page()

        self.assertFalse(page.open_test_report())
        self.warning_dialog.assert_called_once()
        self.assertIn("先加载", self.warning_dialog.call_args.args[2])

    def test_open_report_without_a_report_service_warns(self):
        page = self._page(chooser=lambda: _amplifier_dto())
        self.assertTrue(page.load_test_data())

        self.assertFalse(page.open_report_button.isEnabled())
        self.assertFalse(page.open_test_report())
        self.warning_dialog.assert_called_once()
        self.assertIn("未装配历史运行服务", self.warning_dialog.call_args.args[2])

    def test_background_export_keeps_gui_responsive_and_close_timeout_is_retryable(self):
        from PySide6.QtCore import QThread, QTimer
        export = _BlockingExport()
        page = self._page_with_loaded_result(export)
        ticks = []
        page.export(ExportFormat.REPORT)
        self.assertTrue(export.controls.started.wait(1000))
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(_wait_until(lambda: bool(ticks)))
        self.assertIsNot(export.worker_threads[0], QThread.currentThread())
        self.information_dialog.assert_not_called()

        self.assertFalse(page.close())
        self.assertFalse(page._closed)
        export.controls.unblock()
        self.assertTrue(_wait_until(lambda: not page._runner._thread.isRunning()))
        self.assertTrue(page.close())
        self.assertTrue(page._closed)
        self.information_dialog.assert_not_called()

    def test_export_success_from_replaced_result_is_not_reported(self):
        export = _BlockingExport()
        page = self._page_with_loaded_result(export)
        page.export(ExportFormat.REPORT)
        self.assertTrue(export.controls.started.wait(1000))
        page.chooser = lambda: _amplifier_dto("run::new::result.json")
        self.assertTrue(page.load_test_data())
        export.controls.unblock()
        self.assertTrue(_wait_until(lambda: not page._runner.busy))
        self.information_dialog.assert_not_called()

    def test_page_activation_refreshes_report_availability(self):
        service = _RecordingReportLocation(
            ResultReportLocation(
                RESULT_ID,
                ResultReportState.MISSING,
                reason="报告缺失",
            )
        )
        page = self._page_with_loaded_result(None, run_history_service=service)
        self.assertFalse(page.open_report_button.isEnabled())

        service.report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/amplifier_report.html",
        )
        page.on_activated()
        self.assertTrue(_wait_until(lambda: not page._runner.busy))

        self.assertTrue(page.open_report_button.isEnabled())

    # -- 选择历史结果 -------------------------------------------------------

    def test_default_chooser_opens_the_history_result_dialog(self):
        class _Dialog:
            def __init__(self, history, *, log_callback=None, parent=None):
                self.history = history
                self.loaded_result = _amplifier_dto()

            def exec(self):
                return QDialog.Accepted

        page = self._page()

        with patch(
            "presentation.qt.visualization_page.HistoryResultDialog", _Dialog
        ):
            self.assertTrue(page.load_test_data())

        self.assertEqual(page.loaded_result_id, RESULT_ID)

    def test_cancelled_history_result_dialog_keeps_the_page_empty(self):
        class _Dialog:
            def __init__(self, history, *, log_callback=None, parent=None):
                self.loaded_result = None

            def exec(self):
                return QDialog.Rejected

        page = self._page()

        with patch(
            "presentation.qt.visualization_page.HistoryResultDialog", _Dialog
        ):
            self.assertFalse(page.load_test_data())

        self.assertIsNone(page.loaded_result_id)
        self.assertEqual(page.freq_label.text(), "未加载数据")

    # -- 浏览 ---------------------------------------------------------------

    def test_loading_keeps_the_history_identifier_and_first_frequency(self):
        page = self._page(chooser=lambda: _amplifier_dto())

        self.assertTrue(page.load_test_data())

        self.assertEqual(page.loaded_result_id, RESULT_ID)
        self.assertEqual(page.loaded_filename, "amplifier_measurement.json")
        self.assertEqual(page.frequency_list, [4.8, 5.2])
        self.assertEqual(page.current_freq_index, 0)
        self.assertEqual(page.freq_label.text(), "4.8 GHz (1/2)")
        self.assertFalse(page.freq_prev_btn.isEnabled())
        self.assertTrue(page.freq_next_btn.isEnabled())
        self.assertTrue(page.save_as_button.isEnabled())

    def test_frequency_navigation_uses_compact_icon_buttons(self):
        page = self._page()
        self.assertEqual(page.freq_prev_btn.text(), "\u25c0")
        self.assertEqual(page.freq_next_btn.text(), "\u25b6")
        self.assertEqual(page.freq_prev_btn.toolTip(), "上一个频点")
        self.assertEqual(page.freq_next_btn.toolTip(), "下一个频点")
        self.assertEqual(page.freq_label.minimumWidth(), 88)

    def test_left_panel_is_the_shared_fixed_width(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        from presentation.qt.theme import MEASUREMENT_LEFT_PANEL_WIDTH

        page = self._page()
        self.assertIs(page.control_panel, page.layout().itemAt(0).widget())
        page.resize(1400, 900)
        page.show()
        self.app.processEvents()
        self.assertEqual(page.control_panel.width(), MEASUREMENT_LEFT_PANEL_WIDTH)
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_frequency_navigation_updates_the_label(self):
        page = self._page(chooser=lambda: _amplifier_dto())
        self.assertTrue(page.load_test_data())

        page.next_frequency()

        self.assertEqual(page.current_freq_index, 1)
        self.assertEqual(page.freq_label.text(), "5.2 GHz (2/2)")
        self.assertTrue(page.freq_prev_btn.isEnabled())
        self.assertFalse(page.freq_next_btn.isEnabled())

        page.prev_frequency()
        self.assertEqual(page.current_freq_index, 0)

    def test_cancelled_chooser_keeps_the_page_without_data(self):
        page = self._page(chooser=lambda: None)

        self.assertFalse(page.load_test_data())

        self.assertIsNone(page.loaded_result_id)
        self.assertEqual(page.freq_label.text(), "未加载数据")
        self.assertFalse(page.freq_next_btn.isEnabled())
        self.assertFalse(page.save_as_button.isEnabled())

    def test_load_failure_returns_to_the_empty_state(self):
        page = self._page(chooser=lambda: _amplifier_dto())
        self.assertTrue(page.load_test_data())

        page.chooser = self._raise
        self.assertFalse(page.load_test_data())

        self.assertIsNone(page.loaded_result)
        self.assertIsNone(page.loaded_result_id)
        self.assertEqual(page.freq_label.text(), "数据加载失败")
        self.assertFalse(page.save_as_button.isEnabled())
        self.assertTrue(any("数据加载失败" in line for line in self.logs))

    @staticmethod
    def _raise():
        raise ValueError("结果文件不可读")


if __name__ == "__main__":
    unittest.main()
