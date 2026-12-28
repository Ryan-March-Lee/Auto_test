"""Quick 历史会话：真实线程、完整服务身份与迟到回调隔离。"""

import os
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtWidgets import QApplication

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.dto.export_requests import ExportFormat, ExportOutcome
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.quick.history_session import HistorySession
from presentation.qt.stage_result_loading import (
    is_unfinished_load_key,
    list_unfinished_resume_tasks,
    load_selected_result,
    load_unfinished_resume_task,
)
from tests.support.background_task_controls import pump_until

RESULT_ID = "run::quick::results/amplifier.json"


def _loaded(result_id=RESULT_ID):
    return LoadedResultDto(result_id, "amplifier.json", AmplifierMeasurementResult(
        run_id="quick", frequencies=(AmplifierFrequencyResult(
            frequency_ghz="5.2", sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]}),)))


def _wait_until(predicate, timeout_ms=3000):
    return pump_until(predicate, timeout_ms=timeout_ms)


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
        self.result = None

    def list_results(self):
        self.list_calls += 1
        self.list_started.set()
        self.list_release.wait(3.0)
        return list(self.rows)

    def load(self, result_id):
        self.load_ids.append(result_id)
        self.load_started.set()
        self.load_release.wait(3.0)
        if self.result is not None:
            return self.result
        return _loaded("wrong" if self.mismatch else result_id)


class _Reports:
    def __init__(self):
        self.report = ResultReportLocation(RESULT_ID, ResultReportState.AVAILABLE,
                                           location="reports/report.html")
        self.result_ids = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False

    def report_for_result(self, result_id):
        self.result_ids.append(result_id)
        self.started.set()
        if self.block:
            self.release.wait(3.0)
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
            self.release.wait(3.0)
        return ExportOutcome(request.result_id, request.format, "amplifier.json", "out.html")


class _EqualButDistinctExports(_Exports):
    def __eq__(self, other):
        return True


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
        self.assertTrue(self.query.load_started.wait(1.0), (self.session.rows, self.session.errorText))
        self.assertTrue(_wait_until(lambda: self.session.history.loaded is not None
                                     and self.session.reportAvailable and not self.session.busy), self.logs)

    def test_frequency_navigation_slots_share_the_loaded_browsing_state(self):
        self.query.result = LoadedResultDto(RESULT_ID, "amplifier.json", AmplifierMeasurementResult(
            run_id="quick", frequencies=(
                AmplifierFrequencyResult(frequency_ghz="5.2", sweep_data={"input_power_dut": [-10.0]}),
                AmplifierFrequencyResult(frequency_ghz="5.3", sweep_data={"input_power_dut": [-10.0]}),
                AmplifierFrequencyResult(frequency_ghz="5.4", sweep_data={"input_power_dut": [-10.0]}),
            )))
        self._load()
        actions = self.session.historyActions
        self.assertEqual(self.session.frequencyText, "5.2 GHz (1/3)")
        self.assertEqual(actions.frequencyText, self.session.frequencyText)
        self.assertFalse(actions.hasPrevious)
        self.assertTrue(actions.hasNext)
        self.session.nextFrequency()
        self.assertEqual(self.session.frequencyText, "5.3 GHz (2/3)")
        self.assertTrue(actions.hasPrevious)
        self.assertTrue(actions.hasNext)
        self.session.previousFrequency()
        self.assertEqual(self.session.frequencyText, "5.2 GHz (1/3)")

    def test_slow_list_and_load_do_not_block_gui_and_reject_duplicate_clicks(self):
        self.query.list_release.clear()
        self.query.load_release.clear()
        self.session.openPicker()
        self.assertTrue(self.query.list_started.wait(1.0))
        self.session.refresh()
        self.assertEqual(self.query.list_calls, 1)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(_wait_until(lambda: bool(ticks)))
        self.query.list_release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.session.select(0)
        self.session.loadSelected()
        self.assertTrue(self.query.load_started.wait(1.0))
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

        exports = _EqualButDistinctExports()
        self.session.use_services(self._services(exports=exports))
        self.assertIs(self.session._exports, exports)

    def test_slow_report_refresh_keeps_gui_responsive_without_opening_url(self):
        self.session.history.show(_loaded())
        self.reports.block = True
        self.reports.release.clear()
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl") as open_url:
            self.session.refresh_report()
            self.assertTrue(self.reports.started.wait(1.0))
            self.assertEqual(self.session.reportHint, "正在定位测试报告…")
            ticks = []
            QTimer.singleShot(0, lambda: ticks.append(True))
            self.assertTrue(_wait_until(lambda: bool(ticks)))
            self.reports.release.set()
            self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertEqual(self.reports.result_ids, [RESULT_ID])
        self.assertTrue(self.session.reportAvailable)
        self.assertEqual(self.session.reportHint, "打开归档报告")
        open_url.assert_not_called()

    def test_report_for_previous_loaded_result_does_not_open_after_loaded_identity_changes(self):
        self._load()
        self.reports.block = True
        self.reports.release.clear()
        self.reports.started.clear()
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            self.session.openReport()
            self.assertTrue(self.reports.started.wait(1.0))
            self.session.openReport()
            self.assertEqual(self.reports.result_ids, [RESULT_ID, RESULT_ID])
            current = self.session.history.show(_loaded("run::new::results/amplifier.json"))
            self.reports.release.set()
            self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertIs(self.session.history.loaded, current)
        open_url.assert_not_called()
        self.assertNotIn("已请求系统打开", self.session.feedback)

    def test_export_only_service_change_invalidates_an_inflight_report(self):
        self._load()
        self.reports.block = True
        self.reports.release.clear()
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            self.session.openReport()
            self.assertTrue(self.reports.started.wait(1.0))
            exports = _Exports()
            self.session.use_services(self._services(exports=exports))
            self.assertIs(self.session._exports, exports)
            self.assertIs(self.session._reports, self.reports)
            self.assertIs(self.session.history.query, self.query)
            self.reports.release.set()
            self.assertTrue(_wait_until(lambda: not self.session.busy))
        open_url.assert_not_called()

    def test_report_refresh_requested_while_cancelled_task_is_busy_runs_after_finish(self):
        previous = self.session.history.show(_loaded())
        self.reports.block = True
        self.reports.started.clear()
        self.session.refresh_report()
        self.assertTrue(self.reports.started.wait(1.0))

        # 离开再返回页面会在旧任务仍 busy 时请求新的状态刷新。
        self.session.cancel()
        self.session.refresh_report()
        self.assertEqual(self.reports.result_ids, [RESULT_ID])
        self.reports.release.set()
        self.assertTrue(_wait_until(
            lambda: not self.session.busy and self.session.reportAvailable
        ))
        self.assertEqual(self.reports.result_ids, [RESULT_ID, RESULT_ID])
        self.assertIs(self.session.history.loaded, previous)
        self.assertEqual(self.session.reportHint, "打开归档报告")

    def test_pending_report_refresh_is_coalesced_and_closed_session_never_resubmits(self):
        self._load()
        self.exports.block = True
        self.exports.started.clear()
        self.session.requestExport("report")
        self.assertTrue(self.exports.started.wait(1.0))
        self.session.cancel()
        self.session.refresh_report()
        self.session.refresh_report()
        self.exports.release.set()
        self.assertTrue(_wait_until(
            lambda: not self.session.busy and self.session.reportAvailable
        ))
        self.assertEqual(self.reports.result_ids, [RESULT_ID, RESULT_ID])

        self.exports.block = True
        self.exports.started.clear()
        self.session.requestExport("report")
        self.assertTrue(self.exports.started.wait(1.0))
        self.session.cancel()
        self.session.refresh_report()
        self.assertTrue(self.session.close())
        self.exports.release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertEqual(self.reports.result_ids, [RESULT_ID, RESULT_ID])
        self.assertTrue(self.session._closed)

    def test_repeated_cancellation_still_notifies_when_worker_finishes(self):
        self.query.list_release.clear()
        self.session.openPicker()
        self.assertTrue(self.query.list_started.wait(1.0))
        busy_notifications = []
        action_notifications = []
        self.session.busyChanged.connect(lambda: busy_notifications.append(self.session.busy))
        self.session.actionsChanged.connect(lambda: action_notifications.append(self.session.actionsEnabled))

        self.session.cancel()
        self.session.cancel()
        busy_count = len(busy_notifications)
        action_count = len(action_notifications)
        self.query.list_release.set()

        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertEqual(len(busy_notifications), busy_count + 1)
        self.assertEqual(len(action_notifications), action_count + 1)
        self.assertIs(busy_notifications[-1], False)
        self.assertIs(action_notifications[-1], True)
        self.assertEqual(self.session.rows, [])
        self.assertIsNone(self.session.history.selected)

    def test_old_list_result_is_dropped_after_service_switch(self):
        self.query.list_release.clear()
        self.session.openPicker()
        self.assertTrue(self.query.list_started.wait(1.0))
        replacement = _Query()
        replacement.rows = [ResultFileDto(
            "run::replacement::results/amplifier.json", "replacement.json", "功放测试",
            datetime(2026, 12, 9), run_id="replacement")]
        replacement.list_release.set()
        replacement.load_release.set()

        self.session.use_services(self._services(results=replacement))
        self.query.list_release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))

        self.assertIs(self.session.history.query, replacement)
        self.assertEqual(self.session.rows, [])
        self.session.openPicker()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertEqual([row["filename"] for row in self.session.rows], ["replacement.json"])

    def test_cancelled_load_does_not_refresh_the_previous_result_report(self):
        previous = self.session.history.show(_loaded())
        self.query.load_release.clear()
        self.session.openPicker()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.session.select(0)
        self.session.loadSelected()
        self.assertTrue(self.query.load_started.wait(1.0))

        self.session.cancel()
        self.query.load_release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))

        self.assertFalse(self.reports.started.is_set())
        self.assertIs(self.session.history.loaded, previous)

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
            self.assertTrue(self.reports.started.wait(1.0))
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
        self.assertTrue(self.exports.started.wait(1.0))
        new_exports = _Exports()
        self.session.use_services(self._services(exports=new_exports))
        self.assertIs(self.session._exports, new_exports)
        self.exports.release.set()
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertNotIn("已另存", self.session.feedback)

    def test_export_success_and_failure_feedback_are_dropped_after_loaded_identity_changes(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                self._load()
                self.exports.started.clear()
                self.logs.clear()
                self.exports.block = True
                self.exports.release.clear()
                if fail:
                    def fail_export(request):
                        self.exports.started.set()
                        self.exports.release.wait(3.0)
                        raise OSError("disk full")
                    self.exports.execute = fail_export
                self.session._set_feedback("当前结果提示")
                self.session.requestExport("report")
                self.assertTrue(self.exports.started.wait(1.0))
                current = self.session.history.show(_loaded("run::new::results/amplifier.json"))
                self.exports.release.set()
                self.assertTrue(_wait_until(lambda: not self.session.busy))
                self.assertIs(self.session.history.loaded, current)
                self.assertEqual(self.session.feedback, "当前结果提示")
                self.assertEqual(self.logs, ["当前结果提示"])
                self.exports = _Exports()
                self.session.use_services(self._services(exports=self.exports))
                self.exports.block = False
                self.exports.release.set()

    def test_export_outcome_must_match_the_frozen_request(self):
        self._load()
        self.exports.execute = lambda request: ExportOutcome("other", request.format, "amplifier.json", "out.html")
        self.session.requestExport("report")
        self.assertTrue(_wait_until(lambda: not self.session.busy))
        self.assertIn("其他结果或格式", self.session.feedback)
        self.assertNotIn("已另存", self.session.feedback)

    def test_export_dialog_accept_rejects_loaded_identity_changed_while_picker_was_open(self):
        self._load()
        with patch("presentation.qt.quick.history_session.QStandardPaths.writableLocation",
                   return_value=str(Path.home())):
            self.session.requestExport("csv")
        revision = self.session.exportRevision
        self.session.history.show(_loaded("run::new::results/amplifier.json"))
        self.session.acceptExport(revision, QUrl.fromLocalFile(str(Path.home() / "stale.csv")))
        self.assertEqual(self.exports.requests, [])
        self.assertIsNone(self.session._pending_export)

    def test_export_freezes_request_and_close_timeout_can_be_retried(self):
        self._load()
        self.exports.block = True
        self.exports.release.clear()
        self.session.requestExport("report")
        self.assertTrue(self.exports.started.wait(1.0))
        request = self.exports.requests[0]
        self.assertEqual((request.result_id, request.format, request.target),
                         (RESULT_ID, ExportFormat.REPORT, None))
        self.assertFalse(self.session.close())
        self.assertFalse(self.session._closed)
        self.exports.release.set()
        self.assertTrue(_wait_until(lambda: not self.session._runner._thread.isRunning()))
        self.assertTrue(self.session.close())
        self.assertNotIn("已另存", self.session.feedback)




from application.dto import (
    CableLossMeasurementResult,
    CableLossRow,
    DriverPowerMappingMeasurementResult,
    MeasurementStatus,
)


class S43HistorySessionAllStageReportTests(unittest.TestCase):
    """S4.3：HistorySession 去掉非功放拦截，三类报告按 report_for_result 状态展示/打开。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _loaded_for(self, stage: str, result_id: str) -> LoadedResultDto:
        if stage == "cable_loss":
            dto = CableLossMeasurementResult(
                run_id="quick", measurement_id="m_cable",
                points=(CableLossRow(frequency_ghz="5.2", cable_losses={"cable1": 1.0, "cable2": 1.0}),),
            )
        elif stage == "driver_mapping":
            from application.dto import DriverMappingRawPoint
            dto = DriverPowerMappingMeasurementResult(
                run_id="quick", measurement_id="m_driver",
                raw_points=(DriverMappingRawPoint(frequency_ghz="5.2", source_power_dbm=-20.0, driver_output_power_dbm=0.0),),
            )
        else:
            dto = _loaded(result_id).result
        return LoadedResultDto(result_id, f"{stage}.json", dto)

    def _make_session(self, loaded):
        query = _Query()
        query.list_release.set()
        query.load_release.set()
        query.result = loaded
        query.rows = [
            ResultFileDto(loaded.result_id, loaded.filename, "测试", datetime(2026, 12, 8), run_id="quick")
        ]
        reports = _Reports()
        exports = _Exports()
        session = HistorySession(
            query, reports=reports, exports=exports, parent=None,
            can_open=lambda: True, log=lambda _m: None,
        )
        self.addCleanup(session.close)
        return session, query, reports, exports

    def _load_into(self, session):
        session.openPicker()
        self.assertTrue(_wait_until(lambda: not session.busy))
        session.select(0)
        session.loadSelected()
        self.assertTrue(_wait_until(lambda: session.history.loaded is not None and not session.busy))

    def test_non_amplifier_new_stage_tasks_delegate_to_report_for_result_and_open_available(self):
        for stage in ("cable_loss", "driver_mapping"):
            for state, expected_open in (
                (ResultReportState.AVAILABLE, True),
                (ResultReportState.PENDING, False),
                (ResultReportState.UNAVAILABLE, False),
                (ResultReportState.MISSING, False),
            ):
                with self.subTest(stage=stage, state=state.value):
                    rid = f"stage::{stage}::mid_{stage}"
                    session, _query, reports, exports = self._make_session(self._loaded_for(stage, rid))
                    if state is ResultReportState.AVAILABLE:
                        reports.report = ResultReportLocation(rid, state, location=f"artifacts/{stage}_report.html")
                    else:
                        reports.report = ResultReportLocation(
                            rid, state, reason=f"{stage} {state.value} 提示原因"
                        )

                    with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
                        self._load_into(session)
                        self.assertTrue(_wait_until(lambda: reports.result_ids and not session.busy))
                        self.assertIn(rid, reports.result_ids, "非功放不得被 HistorySession 本地拦截")
                        self.assertTrue(_wait_until(lambda: not session.busy))
                        if expected_open:
                            self.assertTrue(_wait_until(lambda: session.reportAvailable and not session.busy))
                            self.assertTrue(session.historyActions.canOpenReport)
                            open_url.reset_mock()
                            session.openReport()
                            self.assertTrue(_wait_until(lambda: open_url.call_count == 1 and not session.busy))
                            open_url.assert_called_once_with(QUrl.fromLocalFile(f"artifacts/{stage}_report.html"))
                        else:
                            expected_hint = f"{stage} {state.value} 提示原因"
                            self.assertFalse(session.reportAvailable)
                            self.assertFalse(session.historyActions.canOpenReport)
                            self.assertEqual(session.reportHint, expected_hint)
                            session.openReport()
                            self.assertTrue(_wait_until(lambda: session.feedback and not session.busy))
                            open_url.assert_not_called()
                            self.assertEqual(session.feedback, expected_hint)
                        self.assertEqual(exports.requests, [], "报告定位/打开不得触发导出或生成")

    def test_legacy_non_amplifier_not_applicable_report_hint_never_opens_url(self):
        rid = "stage::cable_loss::legacy_1"
        session, _q, reports, _e = self._make_session(self._loaded_for("cable_loss", rid))
        reports.report = ResultReportLocation(
            rid, ResultReportState.NOT_APPLICABLE, reason="只有主功放测试结果会生成测试报告"
        )
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            self._load_into(session)
            self.assertTrue(_wait_until(lambda: reports.result_ids and not session.busy))
            self.assertIn(rid, reports.result_ids)
            self.assertFalse(session.reportAvailable)
            self.assertIn("主功放", session.reportHint)
            session.openReport()
            self.assertTrue(_wait_until(lambda: session.feedback and not session.busy))
            open_url.assert_not_called()

    def test_amplifier_and_non_applicable_states_render_state_specific_hints(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            for state in (
                ResultReportState.NOT_APPLICABLE,
                ResultReportState.PENDING,
                ResultReportState.MISSING,
                ResultReportState.UNAVAILABLE,
            ):
                with self.subTest(stage=stage, state=state.value):
                    rid = f"stage::{stage}::hint_{state.value}"
                    loaded = self._loaded_for(stage, rid)
                    session, _q, reports, exports = self._make_session(loaded)
                    reports.report = ResultReportLocation(
                        rid, state, reason=f"具体原因 {state.value}"
                    )
                    with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
                        self._load_into(session)
                        self.assertTrue(_wait_until(lambda: reports.result_ids and not session.busy))
                        self.assertTrue(_wait_until(lambda: not session.busy))
                        expected_hint = f"具体原因 {state.value}"
                        self.assertFalse(session.reportAvailable)
                        self.assertFalse(session.historyActions.canOpenReport)
                        self.assertEqual(session.reportHint, expected_hint)
                        session.openReport()
                        self.assertTrue(_wait_until(lambda: session.feedback == expected_hint and not session.busy))
                        open_url.assert_not_called()
                    self.assertEqual(exports.requests, [])

    def test_blank_reason_falls_back_to_state_specific_default_hint(self):
        cases = (
            (ResultReportState.PENDING, "pending"),
            (ResultReportState.MISSING, "缺失"),
            (ResultReportState.UNAVAILABLE, "不可用"),
            (ResultReportState.NOT_APPLICABLE, "不适用"),
        )
        for state, token in cases:
            with self.subTest(state=state.value):
                rid = f"stage::cable_loss::blank_{state.value}"
                session, _q, reports, _e = self._make_session(
                    self._loaded_for("cable_loss", rid)
                )
                reports.report = ResultReportLocation(rid, state, reason=None)
                self._load_into(session)
                self.assertTrue(_wait_until(lambda: reports.result_ids and not session.busy))
                self.assertTrue(_wait_until(lambda: token in session.reportHint and not session.busy))
                self.assertFalse(session.reportAvailable)

    def test_switching_between_new_task_and_legacy_result_refreshes_report_state_cleanly(self):
        rid_new = "stage::cable_loss::cable_loss_" + "a" * 32
        session, _q, reports, _exports = self._make_session(
            self._loaded_for("cable_loss", rid_new)
        )
        reports.report = ResultReportLocation(
            rid_new,
            ResultReportState.AVAILABLE,
            location="runs/20261227T010203Z_a1b2c3d4/artifacts/cable_loss_report.html",
        )
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            self._load_into(session)
            self.assertTrue(_wait_until(lambda: session.reportAvailable and not session.busy))
            self.assertEqual(session.reportHint, "打开归档报告")
            session.openReport()
            self.assertTrue(_wait_until(lambda: open_url.call_count == 1 and not session.busy))

            # 切换到旧非主功放结果（NOT_APPLICABLE）：不残留旧可用位置或打开动作。
            rid_legacy = "run::20261020T010203Z_oldleg01::inputs/cable_loss.json"
            legacy_dto = self._loaded_for("cable_loss", rid_legacy)
            reports.report = ResultReportLocation(
                rid_legacy, ResultReportState.NOT_APPLICABLE, reason="只有主功放测试结果会生成测试报告"
            )
            session.history.show(legacy_dto)
            session.refresh_report()
            self.assertTrue(_wait_until(lambda: not session.busy and reports.result_ids[-1] == rid_legacy))
            self.assertTrue(
                _wait_until(lambda: session.reportHint == "只有主功放测试结果会生成测试报告")
            )
            self.assertFalse(session.reportAvailable)
            self.assertFalse(session.historyActions.canOpenReport)
            calls_before = open_url.call_count
            session.openReport()
            self.assertTrue(_wait_until(lambda: session.feedback and not session.busy))
            self.assertEqual(open_url.call_count, calls_before)

    def test_explicit_stage_result_loading_rejects_non_completed_double_and_never_overwrites_selection(self):
        mid = "cable_loss_" + "b" * 32

        def _make_loaded(status):
            extra = (
                {"termination": {"intent": "stop", "reason": "用户停止"}}
                if status is MeasurementStatus.CANCELLED
                else {"error": "模拟失败"}
            )
            dto = CableLossMeasurementResult(
                run_id="quick", measurement_id=mid, status=status,
                points=(CableLossRow(frequency_ghz="5.2", cable_losses={"cable1": 1.0}),),
                **extra,
            )
            return LoadedResultDto(f"stage::cable_loss::{mid}", f"{mid}.json", dto)

        class _LooseQuery:
            def __init__(self, loaded):
                self._loaded = loaded

            def load_stage_result(self, stage, path):
                return self._loaded

        for status in (MeasurementStatus.CANCELLED, MeasurementStatus.FAILED):
            logs = []
            result = load_selected_result(
                f"/tmp/{mid}.json",
                results=_LooseQuery(_make_loaded(status)),
                stage="cable_loss",
                label="线损",
                log=logs.append,
            )
            self.assertIsNone(result, status)
            self.assertTrue(any("completed" in line for line in logs), logs)

        ok = load_selected_result(
            f"/tmp/{mid}.json",
            results=_LooseQuery(_make_loaded(MeasurementStatus.COMPLETED)),
            stage="cable_loss",
            label="线损",
            log=lambda _m: None,
        )
        self.assertIsNotNone(ok)
        self.assertEqual(ok[0], f"/tmp/{mid}.json")

    def test_unfinished_loading_helpers_use_only_readonly_port_and_reject_unfinished_keys(self):
        summary = SimpleNamespace(stage_task_id="20261227T010203Z_u1a2:amplifier")
        detail = SimpleNamespace(summary=summary)

        class _Discovery:
            def __init__(self):
                self.list_calls = 0
                self.load_calls = []
                self.write_calls = []

            def list_incomplete_tasks(self):
                self.list_calls += 1
                return (summary,)

            def load_task(self, sid):
                self.load_calls.append(sid)
                return detail

            def delete_task(self, request):
                self.write_calls.append(request)

        disc = _Discovery()
        self.assertTrue(is_unfinished_load_key("unfinished_measurements"))
        self.assertFalse(is_unfinished_load_key("cable_loss"))
        self.assertEqual(len(list_unfinished_resume_tasks(disc)), 1)
        self.assertIs(load_unfinished_resume_task(disc, summary.stage_task_id), detail)
        self.assertEqual(disc.list_calls, 1)
        self.assertEqual(disc.load_calls, [summary.stage_task_id])
        self.assertEqual(disc.write_calls, [])


if __name__ == "__main__":
    unittest.main()
