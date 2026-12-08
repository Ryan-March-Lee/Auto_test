"""Quick 历史会话：真实线程、完整服务身份与迟到回调隔离。"""

import os
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QElapsedTimer, QTimer
from PySide6.QtWidgets import QApplication

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.dto.export_requests import ExportFormat, ExportOutcome
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.quick.history_session import HistorySession

RESULT_ID = "run::quick::results/amplifier.json"


def _loaded(result_id=RESULT_ID):
    return LoadedResultDto(result_id, "amplifier.json", AmplifierMeasurementResult(
        run_id="quick", frequencies=(AmplifierFrequencyResult(
            frequency_ghz="5.2", sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]}),)))


def _wait_until(predicate, timeout_ms=3000):
    app = QApplication.instance()
    timer = QElapsedTimer()
    timer.start()
    while not predicate() and timer.elapsed() < timeout_ms:
        app.processEvents()
        threading.Event().wait(1)
    return predicate()


class _Query:
    def __init__(self):
        self.rows = [ResultFileDto(RESULT_ID, "amplifier.json", "功放测试",
                                   datetime(2026, 12, 8), run_id="quick")]
        self.load_ids = []
        self.list_calls = 0
        self.load_started = threading.Event()
        self.load_release = threading.Event()
        self.list_started = threading.Event()
        self.list_release = threading.Event()
        self.mismatch = False

    def list_results(self):
        self.list_calls += 1
        self.list_started.set()
        self.list_release.wait(3000)
        return list(self.rows)

    def load(self, result_id):
        self.load_ids.append(result_id)
        self.load_started.set()
        self.load_release.wait(3000)
        return _loaded("wrong" if self.mismatch else result_id)


class _Reports:
    def __init__(self):
        self.report = ResultReportLocation(RESULT_ID, ResultReportState.AVAILABLE,
                                           location="reports/report.html")
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False

    def report_for_result(self, result_id):
        self.started.set()
        if self.block:
            self.release.wait(3000)
        return self.report


class _Exports:
    def __init__(self):
        self.requests = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False

    def execute(self, request):
        self.requests.append(request)
        self.started.set()
        if self.block:
            self.release.wait(3000)
        return ExportOutcome(request.result_id, request.format, "amplifier.json", "out.html")


class _EqualButDistinctQuery(_Query):
    def __eq__(self, other):
        return True


class QuickHistorySessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.query = _Query()
        self.query.list_release.set()
        self.query.load_release.set()
        self.reports = _Reports()
        self.exports = _Exports()
        self.logs = []
        self.session = HistorySession(
            self.query, reports=self.reports, exports=self.exports, parent=None,
            can_open=lambda: True, log=self.logs.append)
        self.addCleanup(self.session.close)

    def _services(self, *, results=None, reports=None, exports=None):
        return SimpleNamespace(results=results or self.query,
                               run_history=reports or self.reports,
                               export_requests=exports or self.exports)

    def _load(self):
        self.session.openPicker()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.session.select(0)
        self.assertEqual(self.session.selectedIndex, 0, (self.session.rows, self.session.errorText,
                                                        self.session._generation, self.query.list_calls))
        self.session.loadSelected()
        self.assertTrue(self.query.load_started.wait(1000), (self.session.rows, self.session.errorText))
        self.assertTrue(_wait_until(lambda: self.session.history.loaded is not None
                                     and not self.session.busy), self.logs)

    def test_slow_list_and_load_do_not_block_gui_and_reject_duplicate_clicks(self):
        self.query.list_release.clear()
        self.query.load_release.clear()
        self.session.openPicker()
        self.assertTrue(self.query.list_started.wait(1000))
        self.session.refresh()
        self.assertEqual(self.query.list_calls, 1)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(_wait_until(lambda: bool(ticks)))
        self.query.list_release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.session.select(0)
        self.session.loadSelected()
        self.assertTrue(self.query.load_started.wait(1000))
        self.session.loadSelected()
        self.assertEqual(self.query.load_ids, [RESULT_ID])
        self.query.load_release.set()
        self.assertTrue(_wait_until(lambda: self.session.history.loaded is not None
                                     and not self.session.busy and self.session.reportAvailable),
                        (self.session._rows, self.session.errorText, self.session.reportHint,
                         self.query.load_ids, self.logs))

    def test_equal_but_distinct_service_instances_still_switch(self):
        query = _EqualButDistinctQuery()
        query.list_release.set()
        query.load_release.set()
        self.session.use_services(self._services(results=query))
        self.assertIs(self.session.history.query, query)

    def test_loaded_result_identity_is_checked_before_plot_state_is_applied(self):
        self.query.mismatch = True
        self.session.openPicker()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.session.select(0)
        self.session.loadSelected()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertIsNone(self.session.history.loaded)
        self.assertTrue(any("加载历史结果失败" in line for line in self.logs))

    def test_open_report_runs_in_background_and_only_opens_current_result(self):
        self._load()
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            self.session.openReport()
            self.session.openReport()
            self.assertTrue(_wait_until(lambda: not self.session.busy))
        open_url.assert_called_once()
        self.assertIn("report.html", self.session.feedback)

    def test_full_service_identity_invalidates_report_even_when_results_are_unchanged(self):
        self._load()
        self.reports.block = True
        self.reports.release.clear()
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            self.session.openReport()
            self.assertTrue(self.reports.started.wait(1000))
            new_reports = _Reports()
            self.session.use_services(self._services(reports=new_reports))
            self.assertIs(self.session._reports, new_reports)
            self.reports.release.set()
            self.assertTrue(_wait_until(lambda: not self.session.busy))
        open_url.assert_not_called()
        self.assertIsNone(self.session.history.loaded)

    def test_old_export_callback_does_not_report_after_service_switch(self):
        self._load()
        self.exports.block = True
        self.exports.release.clear()
        self.session.requestExport("report")
        self.assertTrue(self.exports.started.wait(1000))
        new_exports = _Exports()
        self.session.use_services(self._services(exports=new_exports))
        self.assertIs(self.session._exports, new_exports)
        self.exports.release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertNotIn("已另存", self.session.feedback)

    def test_export_freezes_request_and_close_timeout_can_be_retried(self):
        self._load()
        self.exports.block = True
        self.exports.release.clear()
        self.session.requestExport("report")
        self.assertTrue(self.exports.started.wait(1000))
        request = self.exports.requests[0]
        self.assertEqual((request.result_id, request.format, request.target),
                         (RESULT_ID, ExportFormat.REPORT, None))
        self.assertFalse(self.session.close())
        self.assertFalse(self.session._closed)
        self.exports.release.set()
        self.assertTrue(_wait_until(lambda: not self.session._runner._thread.isRunning()))
        self.assertTrue(self.session.close())
        self.assertNotIn("已另存", self.session.feedback)


if __name__ == "__main__":
    unittest.main()
