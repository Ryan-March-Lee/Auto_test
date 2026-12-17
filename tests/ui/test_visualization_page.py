"""H6：历史结果 Widgets 页退役后迁移到独立 QML 历史会话的行为断言。

覆盖报告后台定位与激活刷新、导出目的地与请求冻结、载入失败保留已加载结果、
后台关闭超时重试与迟到回调隔离。旧 Widgets 页面及其弹窗已删除，本模块只验证
QML 历史会话与共享后台任务、导出服务的契约。
"""

import os
import threading
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtWidgets import QApplication

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.dto.export_requests import ExportFormat, ExportOutcome
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.quick.history_session import HistorySession
from tests.support.background_task_controls import pump_until


RUN_ID = "20261028T010203Z_abcdef12"
RESULT_ID = f"run::{RUN_ID}::results/amplifier_measurement.json"


def _wait_until(predicate, timeout_ms=3000):
    return pump_until(predicate, timeout_ms=timeout_ms)


def _amplifier_result(run_id=RUN_ID):
    return AmplifierMeasurementResult(
        run_id=run_id,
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


def _loaded(result_id=RESULT_ID, filename="amplifier_measurement.json"):
    return LoadedResultDto(result_id, filename, _amplifier_result())


class _Query:
    def __init__(self):
        self.rows = [
            ResultFileDto(
                result_id=RESULT_ID,
                filename="amplifier_measurement.json",
                file_type="功放测试",
                modified_at=datetime(2026, 10, 28, 1, 2, 3),
                run_id=RUN_ID,
            ),
        ]
        self.loaders = {RESULT_ID: _loaded}
        self.load_release = threading.Event()
        self.load_release.set()

    def list_results(self):
        return list(self.rows)

    def load(self, result_id):
        self.load_release.wait(3.0)
        return self.loaders[result_id]()


class _Reports:
    def __init__(self, report):
        self.report = report
        self.result_ids = []
        self.block = False
        self.started = threading.Event()
        self.release = threading.Event()

    def report_for_result(self, result_id):
        self.result_ids.append(result_id)
        self.started.set()
        if self.block:
            self.release.wait(3.0)
        return self.report


class _Exports:
    def __init__(self, *, block=False):
        self.requests = []
        self.block = block
        self.started = threading.Event()
        self.release = threading.Event()

    def execute(self, request):
        self.requests.append(request)
        self.started.set()
        if self.block:
            self.release.wait(3.0)
        return ExportOutcome(
            result_id=request.result_id,
            format=request.format,
            filename="amplifier_measurement.json",
            artifact_path=request.target or "test_report.html",
        )


class _HistorySessionCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.logs = []
        self.exported = []
        self.sessions = []
        self.ports = []
        self.addCleanup(self._cleanup_sessions)

    def _track(self, session, query=None):
        self.sessions.append((session, query))

    def _track_port(self, port):
        self.ports.append(port)
        return port

    def _cleanup_sessions(self):
        for port in self.ports:
            release = getattr(port, "release", None)
            if release is not None:
                release.set()
        for session, query in reversed(self.sessions):
            if query is not None:
                query.load_release.set()
            _wait_until(lambda s=session: not s.busy)
            self.assertTrue(session.close())

    def _session(self, *, query=None, reports=None, exports=None, load=True):
        query = query or _Query()
        reports = self._track_port(
            reports
            or _Reports(
                ResultReportLocation(RESULT_ID, ResultReportState.MISSING, reason="报告缺失")
            )
        )
        exports = self._track_port(exports or _Exports())
        session = HistorySession(
            query,
            reports=reports,
            exports=exports,
            parent=None,
            can_open=lambda: True,
            log=self.logs.append,
        )
        session.exportRequested.connect(
            lambda revision, label, suffix, url: self.exported.append(
                (revision, label, suffix, url)
            )
        )
        self._track(session, query)
        if load:
            session.history.show(_loaded())
        return session, query, reports, exports


class HistoryPageReportTests(_HistorySessionCase):
    def test_report_starts_unavailable_and_refreshes_on_activation(self):
        session, _query, reports, _exports = self._session()
        self.assertFalse(session.reportAvailable)
        self.assertEqual(session.reportHint, "请先加载一条历史结果")
        self.assertEqual(reports.result_ids, [])

        session.refresh_report()
        self.assertTrue(_wait_until(lambda: not session.busy))
        self.assertFalse(session.reportAvailable)
        self.assertIn("报告缺失", session.reportHint)
        self.assertFalse(session.historyActions.canOpenReport)

        reports.report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location="reports/run/artifacts/amplifier_report.html",
        )
        session.refresh_report()
        self.assertTrue(_wait_until(lambda: not session.busy))
        self.assertTrue(session.reportAvailable)
        self.assertEqual(session.reportHint, "打开归档报告")
        self.assertTrue(session.historyActions.canOpenReport)
        self.assertEqual(reports.result_ids, [RESULT_ID, RESULT_ID])

    def test_open_report_opens_the_application_layer_location(self):
        location = "reports/run/artifacts/amplifier_report.html"
        reports = _Reports(
            ResultReportLocation(RESULT_ID, ResultReportState.AVAILABLE, location=location)
        )
        session, _query, _reports, _exports = self._session(reports=reports)
        with patch(
            "presentation.qt.quick.history_session.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            session.openReport()
            self.assertTrue(_wait_until(lambda: not session.busy))

        self.assertEqual(open_url.call_args.args[0], QUrl.fromLocalFile(location))
        self.assertIn("已请求系统打开测试报告", session.feedback)

    def test_missing_report_keeps_actions_disabled_until_refresh(self):
        session, _query, reports, _exports = self._session()
        session.refresh_report()
        self.assertTrue(_wait_until(lambda: not session.busy))
        self.assertFalse(session.historyActions.canOpenReport)

        session.openReport()
        self.assertTrue(_wait_until(lambda: not session.busy))
        self.assertIn("报告缺失", session.feedback)
        self.assertFalse(session.reportAvailable)
        self.assertEqual(reports.result_ids, [RESULT_ID, RESULT_ID])


class HistoryPageExportTests(_HistorySessionCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_json_save_uses_loaded_filename_as_default(self):
        session, _query, _reports, exports = self._session()
        with patch(
            "presentation.qt.quick.history_session.QStandardPaths.writableLocation",
            return_value=str(self.root),
        ):
            session.requestExport("json")

        revision, label, suffix, suggested = self.exported[0]
        self.assertEqual((label, suffix), ("JSON", "json"))
        self.assertEqual(
            suggested.toLocalFile(),
            (self.root / "amplifier_measurement.json").as_posix(),
        )
        target = self.root / "copy.json"
        session.acceptExport(revision, QUrl.fromLocalFile(str(target)))
        self.assertTrue(_wait_until(lambda: not session.busy))

        request = exports.requests[0]
        self.assertEqual(request.result_id, RESULT_ID)
        self.assertIs(request.format, ExportFormat.JSON)
        self.assertEqual(request.target, QUrl.fromLocalFile(str(target)).toLocalFile())
        self.assertIn(request.target, session.feedback)

    def test_csv_save_requests_csv_target(self):
        session, _query, _reports, exports = self._session()
        with patch(
            "presentation.qt.quick.history_session.QStandardPaths.writableLocation",
            return_value=str(self.root),
        ):
            session.requestExport("csv")

        revision, label, suffix, suggested = self.exported[0]
        self.assertEqual((label, suffix), ("CSV", "csv"))
        self.assertEqual(
            suggested.toLocalFile(),
            (self.root / "amplifier_measurement.csv").as_posix(),
        )
        target = self.root / "copy.csv"
        session.acceptExport(revision, QUrl.fromLocalFile(str(target)))
        self.assertTrue(_wait_until(lambda: not session.busy))

        self.assertIs(exports.requests[0].format, ExportFormat.CSV)
        self.assertEqual(
            exports.requests[0].target, QUrl.fromLocalFile(str(target)).toLocalFile()
        )

    def test_cancelled_save_dialog_does_not_execute_the_export(self):
        session, _query, _reports, exports = self._session()
        with patch(
            "presentation.qt.quick.history_session.QStandardPaths.writableLocation",
            return_value=str(self.root),
        ):
            session.requestExport("json")
        revision = session.exportRevision
        session.cancelExport(revision)

        self.assertEqual(session.exportRevision, 0)
        session.acceptExport(revision, QUrl.fromLocalFile(str(self.root / "copy.json")))
        self.assertEqual(exports.requests, [])
        self.assertEqual(session.feedback, "")

    def test_save_without_loaded_result_never_falls_back_to_latest(self):
        session, _query, _reports, exports = self._session(load=False)
        self.assertFalse(session.historyActions.canSave)
        session.requestExport("report")

        self.assertEqual(exports.requests, [])
        self.assertEqual(session.exportRevision, 0)
        self.assertEqual(session.feedback, "")

    def test_export_destination_must_be_local_absolute_file(self):
        session, _query, _reports, exports = self._session()
        for url in (
            "https://example.invalid/result.json",
            "file://server/share/result.json",
            "file:////server/share/result.json",
        ):
            with self.subTest(url=url), patch(
                "presentation.qt.quick.history_session.QStandardPaths.writableLocation",
                return_value=str(self.root),
            ):
                session.requestExport("json")
                session.acceptExport(session.exportRevision, QUrl(url))

            self.assertIn("请选择本机文件", session.feedback)
        self.assertEqual(exports.requests, [])

    def test_background_export_keeps_gui_responsive_and_close_timeout_is_retryable(self):
        exports = _Exports(block=True)
        session, _query, _reports, _exports = self._session(exports=exports)
        session.requestExport("report")
        self.assertTrue(exports.started.wait(1.0), self.logs)
        self.assertTrue(session.busy)

        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(_wait_until(lambda: bool(ticks)))

        shutdown = session._runner.shutdown
        with patch.object(
            session._runner,
            "shutdown",
            side_effect=lambda timeout_ms=2000: shutdown(timeout_ms=20),
        ):
            self.assertFalse(session.close())
            self.assertFalse(session._closed)
        exports.release.set()
        self.assertTrue(_wait_until(lambda: not session._runner._thread.isRunning()))
        # 超时关闭已作废本轮 generation；迟到成功回调不得覆盖界面反馈。
        self.assertEqual(session.feedback, "")
        self.assertTrue(session.close())
        self.assertTrue(session._closed)

    def test_export_success_outcome_must_match_frozen_request(self):
        class _MismatchedExports(_Exports):
            def execute(self, request):
                return ExportOutcome("other", request.format, "amplifier.json", "out.html")

        session, _query, _reports, _exports = self._session(exports=_MismatchedExports())
        session.requestExport("report")
        self.assertTrue(_wait_until(lambda: not session.busy))

        self.assertIn("其他结果或格式", session.feedback)
        self.assertNotIn("已另存", session.feedback)


class HistoryPageLoadFailureTests(_HistorySessionCase):
    def _session_with_two_rows(self):
        query = _Query()
        second_id = "run::second::results/amplifier_measurement.json"
        query.rows.append(
            ResultFileDto(
                result_id=second_id,
                filename="second.json",
                file_type="功放测试",
                modified_at=datetime(2026, 10, 28, 1, 3, 3),
                run_id="second",
            )
        )
        query.loaders[second_id] = lambda: _loaded(second_id, "second.json")
        session, _query, _reports, _exports = self._session(query=query, load=False)
        return session, query, second_id

    def test_load_failure_preserves_previous_loaded_result_and_can_retry(self):
        session, query, second_id = self._session_with_two_rows()
        session.openPicker()
        self.assertTrue(_wait_until(lambda: not session.busy))
        session.select(0)
        session.loadSelected()
        self.assertTrue(
            _wait_until(
                lambda: session.history.loaded is not None and not session.busy
            ),
            self.logs,
        )
        first = session.history.loaded
        self.assertEqual(first.result_id, RESULT_ID)

        def fail_second():
            raise OSError("结果文件不可读")

        query.loaders[second_id] = fail_second
        session.openPicker()
        self.assertTrue(_wait_until(lambda: not session.busy))
        session.select(1)
        session.loadSelected()
        self.assertTrue(_wait_until(lambda: not session.busy), self.logs)

        self.assertIs(session.history.loaded, first)
        self.assertEqual(session.history.loaded.result_id, RESULT_ID)
        self.assertIn("结果文件不可读", session.errorText)
        self.assertTrue(any("加载历史结果失败" in line for line in self.logs))
        self.assertFalse(session.busy)
        self.assertIs(session.history.loaded, first)

        query.loaders[second_id] = lambda: _loaded(second_id, "second.json")
        session.loadSelected()
        self.assertTrue(
            _wait_until(
                lambda: session.history.loaded is not None and not session.busy
            ),
            self.logs,
        )
        self.assertEqual(session.history.loaded.result_id, second_id)

    def test_cancelled_chooser_keeps_the_previous_result(self):
        session, _query, _second_id = self._session_with_two_rows()
        session.history.show(_loaded())
        previous = session.history.loaded

        session.openPicker()
        self.assertTrue(_wait_until(lambda: not session.busy))
        session.cancel()

        self.assertFalse(session.pickerOpen)
        self.assertIs(session.history.loaded, previous)


if __name__ == "__main__":
    unittest.main()
