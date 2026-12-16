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

from PySide6.QtCore import QMetaObject, QObject
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QMessageBox
from shiboken6 import isValid

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto
from infrastructure.filesystem.paths import PathService
from presentation.qt.main_window import MainWindow
from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_start_facade import StartMeasurementRequest
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus, MeasurementViewState
from presentation.qt.quick.configuration_window import build_configuration_window
from tests.support.background_task_controls import BlockingTaskControls
from tests.support.gui_contract_doubles import fully_valid_gui_config
from tests.support.qt_cleanup import destroy_qml_window, destroy_widgets, flush_deferred_deletes
from tests.support.quick_stage_rail import wait_for_quick


class Path2HandoffTests(unittest.TestCase):
    """相同的可控等待点进入两套真实窗口，仅替换测量线程及其命令。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self, quick):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        paths = PathService(Path(temporary.name))
        paths.config_file.write_text(json.dumps(fully_valid_gui_config()), encoding="utf-8")
        if quick:
            engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
            page = wizard.workspace.cable_loss_page
            self.addCleanup(destroy_qml_window, window, engine, close=False)
            self.addCleanup(wizard.workspace.release_sessions)
        else:
            window = MainWindow(paths=paths)
            wizard = None
            page = window.cable_loss_page
            self.addCleanup(destroy_widgets, window)
        window.show()
        self.app.processEvents()
        controller = page.controller
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(controller, "_worker", object()))
        stack.enter_context(patch.object(controller, "_active_run_id", "original"))
        stack.enter_context(patch.object(controller, "_state", ControllerState()))
        stack.enter_context(patch.object(page, "_archival_run_id_provider", lambda: "original"))
        stack.enter_context(patch.object(controller, "continue_cable_loss_stage2", return_value=True))
        stack.enter_context(patch.object(controller, "stop", return_value=True))
        return window, wizard, page

    @staticmethod
    def _pause(page):
        kind = MeasurementKind.CABLE_LOSS
        page.controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.WAITING_FOR_CONTINUE))
        page.controller.signals.step_pause.emit("请重新接线")

    @staticmethod
    def _visible(wizard, page):
        if wizard:
            return wizard.workspace.wiring.dialogOpen
        pending = page._pending_wiring
        return pending is not None and pending.dialog.isVisible()

    def _answer(self, wizard, page):
        self.assertTrue(self._visible(wizard, page))
        if wizard:
            wiring = wizard.workspace.wiring
            revision = wiring.revision
            wiring.imageReady(revision, True)
            return lambda accepted: wiring.finish(revision, accepted)
        pending = page._pending_wiring
        pending.dialog._adapter.setImageReady(True)
        return lambda accepted: pending.dialog.accept() if accepted else pending.dialog.reject()

    def test_foreign_pause_and_unready_acceptance_cannot_advance(self):
        for quick in (False, True):
            with self.subTest(quick=quick):
                window, wizard, page = self._window(quick)
                controller = page.controller
                controller._active_run_id = "other"
                self._pause(page)
                self.assertFalse(self._visible(wizard, page))
                self.assertEqual(page._page_session.snapshot().path2_prompts, 0)
                controller._active_run_id = "original"
                self._pause(page)
                if quick:
                    wiring = wizard.workspace.wiring
                    wiring.imageReady(wiring.revision, False)
                    wiring.finish(wiring.revision, True)
                else:
                    dialog = page._pending_wiring.dialog
                    dialog._adapter.setImageReady(False)
                    dialog.accept()
                controller.continue_cable_loss_stage2.assert_not_called()
                controller.stop.assert_not_called()
                self.assertTrue(page._page_session.snapshot().path2_pending)
                self._answer(wizard, page)(True)
                controller.continue_cable_loss_stage2.assert_called_once_with()

    def test_path2_answers_are_owned_by_the_original_wait(self):
        for quick in (False, True):
            window, wizard, page = self._window(quick)
            controller = page.controller
            proceed = controller.continue_cable_loss_stage2
            for case, expected in (
                ("accept", (1, 0)), ("reject", (0, 1)), ("failed", (1, 1)),
                ("worker", (0, 0)), ("run", (0, 1)), ("active_run", (0, 0)),
                ("terminal", (0, 0)), ("failed_after_swap", (1, 0)),
            ):
                with self.subTest(quick=quick, case=case):
                    proceed.reset_mock()
                    controller.stop.reset_mock()
                    controller._worker = object()
                    controller._active_run_id = "original"
                    page._archival_run_id_provider = lambda: "original"
                    self._pause(page)
                    answer = self._answer(wizard, page)
                    prompts = page._page_session.snapshot().path2_prompts
                    self._pause(page)
                    self.assertTrue(page._page_session.snapshot().path2_pending)
                    self.assertEqual(page._page_session.snapshot().path2_prompts, prompts)
                    if case == "worker":
                        controller._worker = object()
                    elif case == "run":
                        page._archival_run_id_provider = lambda: "changed"
                    elif case == "active_run":
                        controller._active_run_id = "changed"
                    elif case == "terminal":
                        controller._set_state(controller.state.kind, controller.state.view_state.stop("结束"))

                    def attempt():
                        if case == "failed_after_swap":
                            controller._worker = object()
                        return case not in ("failed", "failed_after_swap")

                    proceed.side_effect = attempt
                    answer(case != "reject")
                    answer(True)
                    self.assertEqual((proceed.call_count, controller.stop.call_count), expected)
                    self.assertFalse(self._visible(wizard, page))
                    self.assertFalse(page._page_session.snapshot().path2_pending)

    def test_synchronous_pause_replays_once_only_for_an_accepted_unchanged_run(self):
        for quick in (False, True):
            window, wizard, page = self._window(quick)
            controller = page.controller
            for case in ("reject", "swap", "accept"):
                with self.subTest(quick=quick, case=case), ExitStack() as stack:
                    controller._worker = None
                    controller._state = ControllerState()
                    controller.signals.state_changed.emit(controller.state)
                    request = StartMeasurementRequest(MeasurementKind.CABLE_LOSS)
                    if quick:
                        context = wizard.coordinator.measurement_session
                        stack.enter_context(patch.object(context, "measurement_session_ready", return_value=True))
                        stack.enter_context(patch.object(page, "_preflight_start", return_value=request))
                        stack.enter_context(patch.object(page, "_revalidate_start", return_value=request))
                    else:
                        stack.enter_context(patch.object(page._start_facade, "preflight", return_value=request))
                    during_launch = []

                    def launch():
                        controller._worker = object()
                        self._pause(page)
                        self._pause(page)
                        during_launch.append(self._visible(wizard, page))
                        if case == "swap":
                            controller._worker = object()
                        return case != "reject"

                    stack.enter_context(patch.object(
                        page._start_facade, "prepare_confirmed", return_value=SimpleNamespace(launch=launch),
                    ))
                    before = page._page_session.snapshot()
                    if quick:
                        page.start()
                    else:
                        page.start_measurement()
                    self._answer(wizard, page)(True)
                    self.assertEqual(during_launch, [False])
                    after = page._page_session.snapshot()
                    self.assertEqual(after.start_commits - before.start_commits, int(case != "reject"))
                    self.assertEqual(after.path2_prompts - before.path2_prompts, int(case == "accept"))
                    self.assertEqual(self._visible(wizard, page), case == "accept")
                    if case == "accept":
                        self._answer(wizard, page)(True)
                        controller.continue_cable_loss_stage2.assert_called_once_with()
                    controller.stop.assert_not_called()

    def test_exit_has_priority_and_cancel_restores_only_the_same_wait(self):
        for quick in (False, True):
            window, wizard, page = self._window(quick)
            for case in ("arrives", "open", "replaced"):
                with self.subTest(quick=quick, case=case):
                    controller = page.controller
                    controller.continue_cable_loss_stage2.reset_mock()
                    controller._worker = object()
                    old = None
                    if case == "open":
                        self._pause(page)
                        old = self._answer(wizard, page)
                    visible = []

                    def during_exit():
                        if old:
                            old(True)
                        else:
                            self._pause(page)
                        visible.append(self._visible(wizard, page))
                        if case == "replaced":
                            controller._worker = object()
                        return False

                    if quick:
                        self.assertFalse(window.close())
                        self.assertTrue(wizard.closeConfirmationOpen)
                        during_exit()
                        wizard.confirmClose(False)
                    else:
                        with patch.object(window, "_confirm_exit", side_effect=during_exit):
                            self.assertFalse(window.close())
                    self.assertEqual(visible, [False])
                    controller.continue_cable_loss_stage2.assert_not_called()
                    controller.stop.assert_not_called()
                    self.assertEqual(self._visible(wizard, page), case != "replaced")
                    if case != "replaced":
                        if old:
                            old(True)
                            controller.continue_cable_loss_stage2.assert_not_called()
                        self._answer(wizard, page)(True)
                        controller.continue_cable_loss_stage2.assert_called_once_with()
                    self.assertFalse(page._page_session.snapshot().path2_pending)

    def test_approved_exit_discards_the_prompt_and_failed_shutdown_allows_a_new_wait(self):
        for quick in (False, True):
            with self.subTest(quick=quick):
                window, wizard, page = self._window(quick)
                controller = page.controller
                self._pause(page)
                old = self._answer(wizard, page)
                with patch.object(controller, "shutdown", return_value=False) as shutdown:
                    if quick:
                        self.assertFalse(window.close())
                        wizard.confirmClose(True)
                    else:
                        with patch.object(window, "_confirm_exit", return_value=True):
                            self.assertFalse(window.close())
                    shutdown.assert_called_once_with(timeout_ms=5000)
                self.assertFalse(self._visible(wizard, page))
                self.assertFalse(page._page_session.snapshot().path2_pending)
                self.assertTrue(window.isVisible())
                controller._worker = object()
                self._pause(page)
                old(True)
                controller.continue_cable_loss_stage2.assert_not_called()
                controller.stop.assert_not_called()
                self._answer(wizard, page)(False)
                controller.stop.assert_called_once_with()


class HistoryWindowShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build(self):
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
        return engine, window, wizard

    def test_each_export_request_uses_a_fresh_save_dialog(self):
        # G3 原生崩溃的最小调用链：同一个 FileDialog 在程序化取消后立刻再次 open，
        # QQuickAbstractDialog 复用的 QWindowsFileDialogHelper 会在 qwindows.dll 里
        # 以 0xC0000005 中止。这里锁定“每次请求都换新实例”，旧实例在关闭后销毁。
        engine, window, wizard = self._build()
        wizard.show_page("visualization")
        self.app.processEvents()
        self.assertEqual(wizard.workspace.stage, "visualization")
        view = wizard.workspace.history
        view.history.show(LoadedResultDto(
            "run::g3::result.json", "result.json", AmplifierMeasurementResult(
                run_id="g3",
                frequencies=(AmplifierFrequencyResult(
                    frequency_ghz="5.2",
                    sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]},
                ),),
            )
        ))
        self.assertTrue(view.actionsEnabled, view.feedback)

        view.requestExport("json")
        self.app.processEvents()
        first = window.findChild(QObject, "historySaveDialog")
        self.assertIsNotNone(first)
        self.assertEqual(first.property("revision"), view.exportRevision)
        QMetaObject.invokeMethod(first, "reject")
        self.assertTrue(wait_for_quick(lambda: not isValid(first)))

        view.requestExport("json")
        self.app.processEvents()
        second = window.findChild(QObject, "historySaveDialog")
        self.assertIsNotNone(second)
        self.assertFalse(isValid(first), "取消后旧另存对话框必须销毁，不能复用同一原生句柄")
        self.assertIsNot(second, first)
        self.assertEqual(second.property("revision"), view.exportRevision)
        QMetaObject.invokeMethod(second, "reject")
        self.assertTrue(wait_for_quick(lambda: not isValid(second)))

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
