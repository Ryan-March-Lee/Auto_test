"""Window-level retry when a history session cannot finish shutdown."""

import json
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QMessageBox
from shiboken6 import isValid

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto
from infrastructure.filesystem.paths import PathService
from presentation.qt.main_window import MainWindow
from presentation.qt.quick.configuration_window import build_configuration_window
from tests.support.background_task_controls import BlockingTaskControls
from tests.support.gui_contract_doubles import fully_valid_gui_config
from tests.support.qt_cleanup import destroy_qml_window, destroy_widgets, flush_deferred_deletes
from tests.support.quick_stage_rail import wait_for_quick


class HistoryWindowShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_failed_history_shutdown_keeps_window_open_and_public_close_can_retry(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        engine, window, wizard = build_configuration_window(
            paths=PathService(Path(temporary.name)), scanner_factory=lambda: None,
        )

        def cleanup():
            wizard.workspace.release_sessions()
            if not engine.is_destroyed:
                destroy_qml_window(window, engine, close=False)
            else:
                flush_deferred_deletes()

        self.addCleanup(cleanup)
        window.show()
        self.app.processEvents()
        permitted = QSignalSpy(wizard.close_binding.closePermitted)
        history = wizard.workspace.history
        controls = BlockingTaskControls()
        self.addCleanup(controls.unblock)

        class BlockingReports:
            def report_for_result(self, result_id):
                controls()
                return ResultReportLocation(
                    result_id, ResultReportState.AVAILABLE, location="reports/report.html"
                )

        history.use_services(SimpleNamespace(
            results=history.history.query,
            run_history=BlockingReports(),
            export_requests=history._exports,
        ))
        loaded = history.history.show(LoadedResultDto(
            "run::close::result.json", "result.json", AmplifierMeasurementResult(
                run_id="close",
                frequencies=(AmplifierFrequencyResult(
                    frequency_ghz="5.2",
                    sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]},
                ),),
            )
        ))
        shutdown = history._runner.shutdown
        sessions = tuple(wizard.workspace._sessions.values())
        with ExitStack() as stack:
            # Exercise the real bounded shutdown without making the test wait two
            # seconds; the worker itself remains genuinely blocked.
            stack.enter_context(patch.object(
                history._runner, "shutdown",
                side_effect=lambda timeout_ms=2000: shutdown(timeout_ms=20),
            ))
            session_closes = [
                stack.enter_context(patch.object(session, "close", wraps=session.close))
                for session in sessions
            ]
            history.refresh_report()
            self.assertTrue(controls.wait_started(1000))

            wizard.close_binding.requestClose()
            self.app.processEvents()
            self.assertTrue(window.isVisible())
            self.assertTrue(isValid(engine))
            self.assertIs(wizard.workspace.window, window)
            self.assertTrue(history.busy)
            self.assertEqual(permitted.count(), 0)
            for close in session_closes:
                close.assert_not_called()

            controls.unblock()
            self.assertTrue(wait_for_quick(
                lambda: not history._runner._thread.isRunning()
            ))
            self.assertTrue(history.busy)
            wizard.close_binding.requestClose()
            self.assertTrue(wait_for_quick(lambda: not window.isVisible()))
            self.assertEqual(permitted.count(), 1)
            self.assertIs(history.history.loaded, loaded)
            for close in session_closes:
                close.assert_called_once_with()


class WidgetsHistoryWindowShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_slow_report_keeps_window_pages_and_qml_host_alive_until_retry(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        paths = PathService(Path(temporary.name))
        paths.config_file.write_text(json.dumps(fully_valid_gui_config()), encoding="utf-8")
        window = MainWindow(paths=paths)
        page = window.visualization_page
        controls = BlockingTaskControls()

        def cleanup():
            controls.unblock()
            if page._runner.busy:
                self.assertTrue(page.close())
            destroy_widgets(window)
            self.assertFalse(
                isValid(window),
                "Widgets 主窗口关闭后 C++ 对象仍有效；close() 不能作为销毁证明",
            )

        self.addCleanup(cleanup)
        window.show()
        self.app.processEvents()
        self.assertTrue(wait_for_quick(
            lambda: page.data_plot_widget.status() == page.data_plot_widget.Status.Ready
        ))

        class BlockingReports:
            def report_for_result(self, result_id):
                controls()
                return ResultReportLocation(
                    result_id, ResultReportState.AVAILABLE, location="reports/report.html"
                )

        page.run_history_service = BlockingReports()
        page.history.show(LoadedResultDto(
            "run::widgets-close::result.json", "result.json",
            AmplifierMeasurementResult(
                run_id="widgets-close",
                frequencies=(AmplifierFrequencyResult(
                    frequency_ghz="5.2",
                    sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]},
                ),),
            ),
        ))
        page.open_test_report()
        self.assertTrue(controls.wait_started(1000))
        connections = {
            key: len(getattr(candidate, "_controller_connections", ()))
            for key, candidate in window.pages.items()
        }
        shutdown = page._runner.shutdown

        with patch.object(
            page._runner, "shutdown",
            side_effect=lambda timeout_ms=2000: shutdown(timeout_ms=20),
        ), patch("presentation.qt.main_window.QMessageBox.question", return_value=QMessageBox.Yes):
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertTrue(window.centralWidget().isEnabled())
            self.assertTrue(window._page_signals_connected)
            self.assertTrue(page.busy)
            self.assertTrue(isValid(page.data_plot_widget))
            for key, candidate in window.pages.items():
                self.assertFalse(getattr(candidate, "_closed", False))
                self.assertEqual(
                    len(getattr(candidate, "_controller_connections", ())), connections[key]
                )

            controls.unblock()
            self.assertTrue(wait_for_quick(
                lambda: not page._runner._thread.isRunning()
            ))
            self.assertTrue(page.busy)
            self.assertTrue(window.close())
            self.assertFalse(window.isVisible())
            self.assertTrue(page._closed)


if __name__ == "__main__":
    unittest.main()
