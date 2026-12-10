"""真实测量线程的关窗超时、清理重试与未确认端口收管。"""

import inspect
import os
import threading
import time
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication

from application.ports.cancellation import CancellationMode, MeasurementCancelled
from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.window_close import CloseActions, WindowCloseBinding, WindowShutdown
from presentation.qt.workers import DriverMappingWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import flush_deferred_deletes


class _BlockingCleanupService:
    """在 worker 线程的取消边界阻塞，直到测试允许清理继续。"""

    def __init__(self):
        self.measure_entered = threading.Event()
        self.cleanup_entered = threading.Event()
        self.cleanup_release = threading.Event()
        self.cleanup_threads = []

    def set_step_pause_callback(self, _callback):
        pass

    def measure_all_frequencies(self):
        self.measure_entered.set()
        try:
            while True:
                self.cancellation_token.wait(1)
        except MeasurementCancelled:
            self.cleanup_threads.append(threading.get_ident())
            self.cleanup_entered.set()
            if not self.cleanup_release.wait(10):
                raise RuntimeError("测试未释放清理边界")
            raise

    def finish_pending_stop(self):
        raise AssertionError("取消应在测量边界完成清理")


class _RecoveringPort:
    """首次关闭未确认，现场确认后可重试成功。"""

    def __init__(self):
        self.close_calls = 0

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        if self.close_calls == 1:
            return [RuntimeError("RF 未确认关闭")]
        return []


class MeasurementShutdownRetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QCoreApplication.instance() or QCoreApplication([])

    def _coordinator(self, controller):
        from tests.support.qt_runtime_factories import coordinator_factory_kwargs

        return ApplicationCoordinator(
            **coordinator_factory_kwargs(),
            controller=controller,
            gui_data_service=Mock(),
            config_path="config.json",
            log=lambda _message: None,
            warn=lambda _title, _message: None,
            error=lambda _title, _message: None,
        )

    def _actions(self, *, confirm=None, release_pages=None, report_failure=None):
        return CloseActions(
            confirm=confirm or Mock(return_value=True),
            invalidate_wiring=Mock(),
            compensate_finalization=Mock(return_value=True),
            restore_configuration=Mock(),
            stop_scan=Mock(return_value=True),
            release_pages=release_pages or Mock(),
            report_failure=report_failure or Mock(),
        )

    def _blocked_worker(self):
        service = _BlockingCleanupService()

        def factory(*_args, cancellation_token=None, **_kwargs):
            service.cancellation_token = cancellation_token
            return service

        worker = DriverMappingWorker(
            prepared_run=contract_run(),
            measurement_factory=factory,
        )
        controller = MeasurementController(
            {MeasurementKind.DRIVER_MAPPING: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        self.assertTrue(
            controller.start_driver_mapping(
                MeasurementCommand("config.json", contract_run())
            )
        )
        self.assertTrue(service.measure_entered.wait(2))
        return service, worker, controller

    def test_shutdown_timeout_keeps_real_thread_until_cleanup_retry_succeeds(self):
        service, worker, controller = self._blocked_worker()
        gui_thread = threading.get_ident()
        stopped = []
        errors = []
        completions = []
        controller.signals.stopped.connect(stopped.append)
        controller.signals.error.connect(errors.append)
        controller.signals.thread_finished.connect(
            lambda: completions.append(controller.current_worker)
        )
        try:
            started = time.monotonic()
            self.assertFalse(controller.shutdown(timeout_ms=0))
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertTrue(service.cleanup_entered.wait(2))
            self.assertTrue(worker.isRunning())
            self.assertIs(controller.current_worker, worker)
            self.assertTrue(controller.is_busy)
            self.assertIs(controller.state.status, MeasurementStatus.STOPPING)
            self.assertEqual(stopped, [])
            self.assertEqual(completions, [])
            self.assertNotEqual(service.cleanup_threads, [gui_thread])
            self.assertEqual(errors, ["测量线程未能在关闭期限内停止"])

            service.cleanup_release.set()
            self.assertTrue(controller.shutdown(timeout_ms=2000))

            self.assertFalse(worker.isRunning())
            self.assertFalse(controller.is_busy)
            self.assertIsNone(controller.current_worker)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            self.assertEqual(stopped, ["用户停止"])
            self.assertEqual(completions, [None])
            self.assertEqual(len(service.cleanup_threads), 1)
            self.assertEqual(errors, ["测量线程未能在关闭期限内停止"])
        finally:
            service.cleanup_release.set()
            controller.shutdown(5000)
            self.qt_app.processEvents()
            flush_deferred_deletes()

    def test_window_close_waits_for_cleanup_retry_before_releasing_pages(self):
        service, worker, controller = self._blocked_worker()
        coordinator = self._coordinator(controller)
        release_pages = Mock()
        report_failure = Mock()
        # 使用真实 WindowShutdown 与 controller，只通过公开构造参数缩短测试预算；
        # 不替换被测方法，也不把零等待伪装成生产关窗路径。
        shutdown = WindowShutdown(
            coordinator,
            controller,
            self._actions(release_pages=release_pages, report_failure=report_failure),
            measurement_timeout_ms=50,
        )
        binding = WindowCloseBinding(shutdown)
        permitted = []
        binding.closePermitted.connect(lambda: permitted.append(True))
        try:
            binding.requestClose()
            self.assertTrue(service.cleanup_entered.wait(2))
            self.assertFalse(binding.consumePermission())
            self.assertEqual(permitted, [])
            self.assertTrue(worker.isRunning())
            self.assertIs(controller.current_worker, worker)
            self.assertIs(controller.state.status, MeasurementStatus.STOPPING)
            release_pages.assert_not_called()
            self.assertIn("测量线程未能在关闭期限内停止", report_failure.call_args.args[0])

            service.cleanup_release.set()
            binding.requestClose()

            self.assertTrue(binding.consumePermission())
            self.assertFalse(binding.consumePermission())
            self.assertEqual(permitted, [True])
            self.assertFalse(worker.isRunning())
            self.assertIsNone(controller.current_worker)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            release_pages.assert_called_once_with()
            # 超时后重试的停止意图幂等，清理仍在原 worker 内只执行一次。
            self.assertTrue(worker.cancellation_token.is_cancelled)
            self.assertEqual(len(service.cleanup_threads), 1)
            self.assertEqual(
                inspect.signature(WindowShutdown).parameters["measurement_timeout_ms"].default,
                5000,
            )
        finally:
            service.cleanup_release.set()
            controller.shutdown(5000)
            self.qt_app.processEvents()
            flush_deferred_deletes()

    def test_running_cancellation_adopts_unconfirmed_port_as_failed(self):
        port = _RecoveringPort()
        self.assertEqual(len(port.close_all(close_rf=True)), 1)
        primary = MeasurementCancelled(CancellationMode.STOP, "用户停止")
        primary.unreleased_port = port
        measure_entered = threading.Event()

        class UnconfirmedService:
            last_partial_result = None

            def set_step_pause_callback(self, _callback):
                pass

            def measure_all_frequencies(self):
                measure_entered.set()
                raise primary

        worker = DriverMappingWorker(
            prepared_run=contract_run(),
            measurement_factory=lambda *_args, **_kwargs: UnconfirmedService(),
        )
        controller = MeasurementController(
            {MeasurementKind.DRIVER_MAPPING: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        coordinator = self._coordinator(controller)
        errors = []
        stopped = []
        controller.signals.error.connect(errors.append)
        controller.signals.stopped.connect(stopped.append)
        try:
            self.assertTrue(controller.start_driver_mapping(
                MeasurementCommand("config.json", contract_run())
            ))
            self.assertTrue(measure_entered.wait(2))
            self.assertTrue(controller.shutdown(2000))
            self.assertIs(controller.state.status, MeasurementStatus.FAILED,
                          (errors, stopped, controller.state, worker.unreleased_port))
            self.assertEqual(stopped, [])
            self.assertTrue(any("用户停止" in error for error in errors))
            self.assertIsNone(controller.current_worker)
            self.assertIsNone(worker.unreleased_port)
            self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self.assertTrue(coordinator.retry_unreleased_ports())
            self.assertEqual(port.close_calls, 2)
        finally:
            controller.shutdown(5000)
            self.qt_app.processEvents()
            flush_deferred_deletes()

    def test_shutdown_adopts_unconfirmed_port_after_real_worker_exit(self):
        port = _RecoveringPort()
        construction_entered = threading.Event()
        construction_release = threading.Event()

        def fail_construction(**_kwargs):
            construction_entered.set()
            if not construction_release.wait(5):
                raise RuntimeError("测试未释放构造边界")
            port.close_all(close_rf=True)
            error = MeasurementCancelled(CancellationMode.STOP, "用户停止")
            error.unreleased_port = port
            raise error

        worker = DriverMappingWorker(
            prepared_run=contract_run(),
            measurement_factory=fail_construction,
        )
        controller = MeasurementController(
            {MeasurementKind.DRIVER_MAPPING: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        coordinator = self._coordinator(controller)
        errors = []
        adopted_at_completion = []
        controller.signals.error.connect(errors.append)
        controller.signals.thread_finished.connect(
            lambda: adopted_at_completion.append(
                (controller.current_worker, coordinator.has_unreleased_ports())
            )
        )
        try:
            self.assertTrue(
                controller.start_driver_mapping(
                    MeasurementCommand("config.json", contract_run())
                )
            )
            self.assertTrue(construction_entered.wait(2))
            construction_release.set()
            self.assertTrue(controller.shutdown(timeout_ms=2000))

            self.assertFalse(controller.is_busy)
            self.assertIsNone(controller.current_worker)
            self.assertIsNone(worker.unreleased_port)
            self.assertIs(controller.state.status, MeasurementStatus.FAILED)
            self.assertIn("应用用例构造失败", errors[0])
            self.assertIn("stop", errors[0])
            self.assertEqual(adopted_at_completion, [(None, True)])
            self.assertTrue(coordinator.has_unreleased_ports())
            self.assertEqual(coordinator.unreleased_port_count(), 1)
            self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self.assertEqual(port.close_calls, 1)

            self.assertTrue(coordinator.retry_unreleased_ports())

            self.assertFalse(coordinator.has_unreleased_ports())
            self.assertEqual(coordinator.unreleased_port_count(), 0)
            self.assertEqual(port.close_calls, 2)
        finally:
            construction_release.set()
            controller.shutdown(5000)
            self.qt_app.processEvents()
            flush_deferred_deletes()


if __name__ == "__main__":
    unittest.main()
