import os
import unittest
from pathlib import Path
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[2]


class SharedWindowCloseTests(unittest.TestCase):
    def _shutdown(self):
        from presentation.qt.run_flow_state import RunFlowState
        from presentation.qt.window_close import CloseActions, WindowShutdown

        trace = Mock()
        trace.controller.is_busy = True
        trace.controller.shutdown.return_value = True
        trace.coordinator.state = RunFlowState.FINALIZING
        trace.coordinator.stop_instrument_worker.return_value = True
        trace.coordinator.has_pending_run.return_value = True
        trace.coordinator.abandon_pending_run.return_value = True
        trace.coordinator.release_instrument_port.return_value = True
        trace.coordinator.has_unreleased_ports.return_value = False
        trace.confirm.return_value = True
        trace.compensate_finalization.return_value = True
        trace.stop_scan.return_value = True
        actions = CloseActions(
            confirm=trace.confirm, invalidate_wiring=trace.invalidate_wiring,
            compensate_finalization=trace.compensate_finalization,
            restore_configuration=trace.restore_configuration, stop_scan=trace.stop_scan,
            release_pages=trace.release_pages, report_failure=trace.report_failure,
        )
        return WindowShutdown(trace.coordinator, trace.controller, actions), trace, actions

    def test_shared_shutdown_keeps_original_cleanup_order(self):
        from unittest.mock import call

        shutdown, trace, _ = self._shutdown()
        self.assertTrue(shutdown())
        self.assertEqual(trace.mock_calls, [
            call.confirm(), call.invalidate_wiring(), call.controller.shutdown(timeout_ms=5000),
            call.coordinator.stop_instrument_worker(5000), call.compensate_finalization(),
            call.coordinator.has_pending_run(), call.coordinator.abandon_pending_run(),
            call.coordinator.release_instrument_port(), call.coordinator.has_unreleased_ports(),
            call.stop_scan(), call.release_pages(),
        ])

    def test_close_reentered_during_confirmation_does_not_begin_cleanup(self):
        shutdown, trace, _ = self._shutdown()
        trace.confirm.side_effect = shutdown
        self.assertFalse(shutdown())
        trace.confirm.assert_called_once_with()
        trace.invalidate_wiring.assert_not_called()
        trace.controller.shutdown.assert_not_called()
        trace.release_pages.assert_not_called()

    def test_scan_timeout_keeps_pages_and_can_retry(self):
        shutdown, trace, _ = self._shutdown()
        trace.stop_scan.side_effect = [False, True]
        self.assertFalse(shutdown())
        trace.release_pages.assert_not_called()
        self.assertIn("设备扫描线程尚未退出", trace.report_failure.call_args.args[0])
        self.assertTrue(shutdown())
        trace.release_pages.assert_called_once_with()

    def test_scan_failure_message_is_reported_and_still_blocks_release(self):
        from presentation.qt.window_close import ShutdownFailure

        shutdown, trace, _ = self._shutdown()
        message = ShutdownFailure("提交结果未确认：请先检查设备表；核验后再次关闭窗口")
        trace.stop_scan.side_effect = [message, True]

        self.assertFalse(shutdown())
        trace.release_pages.assert_not_called()
        self.assertEqual(trace.report_failure.call_args.args[0], str(message))
        self.assertFalse(message)
        self.assertEqual(str(message), "提交结果未确认：请先检查设备表；核验后再次关闭窗口")

        self.assertTrue(shutdown())
        trace.release_pages.assert_called_once_with()

    def test_finalization_compensation_failure_restores_configuration(self):
        shutdown, trace, _ = self._shutdown()
        trace.compensate_finalization.return_value = False
        self.assertFalse(shutdown())
        trace.restore_configuration.assert_called_once_with()
        trace.coordinator.abandon_pending_run.assert_not_called()
        trace.stop_scan.assert_not_called()
        trace.release_pages.assert_not_called()

    def test_missing_scan_action_is_rejected_at_assembly(self):
        from dataclasses import replace

        _, _, actions = self._shutdown()
        with self.assertRaisesRegex(TypeError, "stop_scan"):
            replace(actions, stop_scan=None)


class WindowShutdownUnreleasedPortTests(unittest.TestCase):
    """关窗必须重试未决清理，否则只剩“检查”时窗口永久拒绝关闭。"""

    def _shutdown(self, *, unreleased: bool, retry: bool, extra: dict | None = None):
        from presentation.qt.run_flow_state import RunFlowState
        from presentation.qt.window_close import CloseActions, WindowShutdown

        trace = Mock()
        trace.controller.is_busy = False
        trace.coordinator.state = RunFlowState.MANUAL_CLEANUP_REQUIRED
        trace.coordinator.stop_instrument_worker.return_value = True
        trace.coordinator.instrument_worker_running.return_value = False
        trace.coordinator.has_pending_run.return_value = False
        trace.coordinator.abandon_pending_run.return_value = True
        trace.coordinator.release_instrument_port.return_value = True
        # 未决清理是关窗唯一会重试的状态：重试成功后才真正解除阻断。
        cleanup = {"unreleased": unreleased}
        trace.coordinator.has_unreleased_ports.side_effect = lambda: cleanup["unreleased"]
        trace.coordinator.unreleased_port_count.side_effect = (
            lambda: 1 if cleanup["unreleased"] else 0
        )

        def _retry():
            cleanup["unreleased"] = not retry
            return retry

        trace.coordinator.retry_unreleased_ports.side_effect = _retry
        trace.stop_scan.return_value = True
        for name, value in (extra or {}).items():
            setattr(trace.coordinator, name, value)
        actions = CloseActions(
            confirm=lambda: True, invalidate_wiring=trace.invalidate_wiring,
            compensate_finalization=lambda: True,
            restore_configuration=trace.restore_configuration, stop_scan=trace.stop_scan,
            release_pages=trace.release_pages, report_failure=trace.report_failure,
        )
        return WindowShutdown(trace.coordinator, trace.controller, actions), trace

    def test_recovered_port_retry_lets_the_window_close(self):
        shutdown, trace = self._shutdown(unreleased=True, retry=True)

        self.assertTrue(shutdown())

        trace.coordinator.retry_unreleased_ports.assert_called_once_with()
        trace.release_pages.assert_called_once_with()

    def test_still_failing_port_keeps_the_window_open_with_a_field_hint(self):
        shutdown, trace = self._shutdown(unreleased=True, retry=False)

        self.assertFalse(shutdown())

        trace.coordinator.retry_unreleased_ports.assert_called_once_with()
        trace.release_pages.assert_not_called()
        message = trace.report_failure.call_args.args[0]
        self.assertIn("重试清理后仍有 1 个仪器端口未确认断开", message)
        self.assertIn("请在现场手动确认仪器已断电", message)

    def test_pending_run_retries_cleanup_before_abandoning(self):
        # 协调器在存在未决端口时拒绝撤销待提交运行；关窗必须先重试清理再撤销。
        shutdown, trace = self._shutdown(
            unreleased=True, retry=True, extra={"has_pending_run": Mock(return_value=True)}
        )
        trace.coordinator.abandon_pending_run.side_effect = [False, True]

        self.assertTrue(shutdown())

        calls = trace.mock_calls
        first_abandon = calls.index(unittest.mock.call.coordinator.abandon_pending_run())
        retry_index = calls.index(unittest.mock.call.coordinator.retry_unreleased_ports())
        self.assertLess(first_abandon, retry_index)
        self.assertEqual(
            sum(1 for call in calls if call == unittest.mock.call.coordinator.abandon_pending_run()),
            2,
        )

    def test_port_still_held_by_measurement_still_blocks_the_close(self):
        shutdown, trace = self._shutdown(
            unreleased=False, retry=False,
            extra={"release_instrument_port": Mock(return_value=False)},
        )

        self.assertFalse(shutdown())

        trace.coordinator.retry_unreleased_ports.assert_not_called()
        trace.release_pages.assert_not_called()
        self.assertIn("仪器端口未能确认清理", trace.report_failure.call_args.args[0])


class QmlWindowCloseBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _window(self, close_request):
        from PySide6.QtCore import QByteArray, QUrl
        from PySide6.QtQml import QQmlApplicationEngine
        from presentation.qt.window_close import WindowCloseBinding

        binding = WindowCloseBinding(close_request)
        engine = QQmlApplicationEngine()
        self.addCleanup(self._destroy_engine, engine, binding)
        engine.rootContext().setContextProperty("testCloseBinding", binding)
        quick_dir = (ROOT / "presentation" / "qt" / "quick").as_uri()
        source = f'''import QtQuick
import QtQuick.Controls
import "{quick_dir}" as Local

ApplicationWindow {{
    id: root
    visible: true
    width: 240
    height: 120
    property string closeError: ""
    Local.WindowCloseHandler {{
        id: closeHandler
        targetWindow: root
        closeBinding: testCloseBinding
        onFailed: function(message) {{ root.closeError = message }}
    }}
    onClosing: function(closeEvent) {{ closeHandler.handleClosing(closeEvent) }}
}}
'''
        engine.loadData(
            QByteArray(source.encode("utf-8")),
            QUrl.fromLocalFile(str(ROOT / "tests" / "window-close-harness.qml")),
        )
        self.assertTrue(engine.rootObjects(), "QML window did not load")
        window = engine.rootObjects()[0]
        self.app.processEvents()
        self.assertTrue(window.isVisible())
        return window, binding, engine

    def _destroy_engine(self, engine, _binding):
        from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes
        for window in engine.rootObjects():
            if window.isVisible():
                window.close()
        self.app.processEvents()
        destroy_widgets(*engine.rootObjects())
        engine.deleteLater()
        flush_deferred_deletes()

    def test_qml_closing_is_rejected_until_python_shutdown_succeeds(self):
        from PySide6.QtGui import QCloseEvent

        attempts = []
        window, _binding, _engine = self._window(
            lambda: attempts.append("cleanup") or True
        )
        event = QCloseEvent()

        self.app.sendEvent(window, event)
        self.app.processEvents()

        self.assertFalse(event.isAccepted())
        self.assertEqual(attempts, ["cleanup"])
        self.assertFalse(window.isVisible())

    def test_failed_qml_shutdown_leaves_window_open_for_a_retry(self):
        outcomes = iter((RuntimeError("page cleanup failed"), True))
        def close_request():
            outcome = next(outcomes, True)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        window, binding, _engine = self._window(close_request)

        with self.assertLogs("presentation.qt.window_close", level="ERROR"):
            self.assertFalse(window.close())
        self.app.processEvents()
        self.assertTrue(window.isVisible())
        self.assertIn("page cleanup failed", window.property("closeError"))
        self.assertFalse(binding.consumePermission())

        self.assertFalse(window.close())
        self.app.processEvents()
        self.assertFalse(window.isVisible())

    def test_false_qml_shutdown_keeps_window_open_for_a_retry(self):
        outcomes = iter((False, True))
        window, binding, _engine = self._window(lambda: next(outcomes))
        failures = []
        binding.closeFailed.connect(failures.append)

        self.assertFalse(window.close())
        self.app.processEvents()
        self.assertTrue(window.isVisible())
        self.assertFalse(binding.consumePermission())
        self.assertEqual(failures, [])

        self.assertFalse(window.close())
        self.app.processEvents()
        self.assertFalse(window.isVisible())
        self.assertFalse(binding.consumePermission())

    def test_second_close_consumes_permission_without_an_extra_cleanup(self):
        shutdown = Mock(return_value=True)
        window, _binding, _engine = self._window(shutdown)
        self.assertFalse(window.close())
        self.assertTrue(window.close())
        self.app.processEvents()
        self.assertFalse(window.isVisible())
        shutdown.assert_called_once_with()

    def test_close_permission_is_one_shot(self):
        from presentation.qt.window_close import WindowCloseBinding

        binding = WindowCloseBinding(lambda: True)
        binding.requestClose()

        self.assertTrue(binding.consumePermission())
        self.assertFalse(binding.consumePermission())


if __name__ == "__main__":
    unittest.main()
