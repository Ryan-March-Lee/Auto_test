"""PG-03 B：真实连接线程、排队业务信号与确定性收尾。"""

import gc
import os
import unittest
import weakref
from threading import Event
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QObject, QTimer, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.connection_worker_binding import ConnectionWorkerBinding
from presentation.qt.workers import InstrumentRecoveryWorker, InstrumentWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import flush_deferred_deletes
from tests.support.qt_runtime_factories import coordinator_factory_kwargs


class _Port:
    def __init__(self, events, name="port"):
        self.events = events
        self.name = name
        self.close_calls = 0

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        self.events.append("close")
        return []


class _Controller(QObject):
    stage_start_failed = Signal(str)
    error = Signal(str)
    thread_finished = Signal()

    def __init__(self):
        super().__init__()
        self.signals = self
        self.current_worker = None
        self.state = SimpleNamespace(is_active=False)
        self.is_busy = False
        self.measurement_port = None

    def set_measurement_port(self, port):
        self.measurement_port = port


class _Window(QObject):
    def __init__(self, coordinator, events):
        super().__init__()
        self.coordinator = coordinator
        self.events = events

    def on_instrument_controller_ready(self, port):
        self.events.append("result")
        self.coordinator.commit_finalization(port)

    def on_instrument_connected(self):
        self.events.append("finished")

    def on_instrument_stopped(self, reason):
        self.events.append("stopped")
        self.coordinator.cancel_finalization(reason)

    def on_instrument_error(self, message):
        self.events.append("error")
        self.coordinator.fail_finalization(message)

    def add_log_message(self, message):
        self.events.append(("log", message))


class ConnectionWorkerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.events = []
        self.run = contract_run()
        self.controller = _Controller()
        self.coordinator = ApplicationCoordinator(
            log=self.events.append,
            warn=lambda _title, message: self.events.append(message),
            error=self.events.append,
            gui_data_service=SimpleNamespace(),
            controller=self.controller,
            config_path="config.json",
            **coordinator_factory_kwargs(instrument_worker_factory=InstrumentWorker),
        )
        self.coordinator.prepared_run = self.run
        self.coordinator._reconnecting = True
        self.coordinator._set_state(RunFlowState.FINALIZING)
        self.window = _Window(self.coordinator, self.events)
        self.binding = ConnectionWorkerBinding(self.window)
        self.workers = []

    def tearDown(self):
        worker = self.coordinator.instrument_worker
        if worker is not None:
            worker.stop()
            self.assertTrue(worker.wait(5000))
            self.app.processEvents()
            flush_deferred_deletes()
        self.binding.unbind()
        self.window.deleteLater()
        flush_deferred_deletes()

    def _start(self, **worker_kwargs):
        def factory(run):
            worker = InstrumentWorker(run, **worker_kwargs)
            self.workers.append(worker)
            return worker

        self.coordinator._instrument_worker_factory = factory
        self.assertTrue(self.coordinator._finalization._start_connection_worker(
            self.run, self.window_bind
        ))
        return self.workers[-1]

    def window_bind(self, worker):
        cleanup = self.binding.bind(worker)

        def unbind():
            self.events.append("unbind")
            cleanup()

        return unbind

    def _logs(self):
        return [event[1] for event in self.events
                if isinstance(event, tuple) and event[0] == "log"]

    def assert_worker_destroyed(self, worker):
        """C++ 销毁不等于 Python 包装对象释放；后者在删除测试强引用后验证。"""
        signals = worker.signals
        self.assertFalse(isValid(worker))
        self.assertFalse(isValid(signals))

    def assert_worker_released(self):
        """确认测试夹具与用例局部变量删除后，Python 包装对象也已释放。"""
        self.workers.clear()
        gc.collect()
        self.assertIsNone(self.worker_ref())
        self.assertIsNone(self.signals_ref())

    def test_normal_success_waits_for_real_thread_and_releases_worker_and_signals(self):
        worker = self._start(connect_factory=lambda _run: _Port(self.events), sleep_fn=lambda _: None)
        self.assertTrue(worker.wait(5000))
        self.assertIs(self.coordinator.instrument_worker, worker)
        self.app.processEvents()
        flush_deferred_deletes()

        self.assertIsNone(self.coordinator.instrument_worker)
        self.assertIsNone(self.coordinator._connection_cleanup)
        self.assertEqual(self.events.count("result"), 1)
        self.assertEqual(self.events.count("finished"), 1)
        self.assertIs(self.coordinator.state, RunFlowState.CONNECTED)
        self.assertEqual(self.controller.measurement_port.close_calls, 0)
        self.worker_ref = weakref.ref(worker)
        self.signals_ref = weakref.ref(worker.signals)
        self.assert_worker_destroyed(worker)
        del worker
        self.assert_worker_released()

    def test_cleanup_discards_already_queued_business_signals(self):
        port = _Port(self.events)
        worker = self._start(connect_factory=lambda _run: port, sleep_fn=lambda _: None)
        self.assertTrue(worker.wait(5000))
        self.assertTrue(self.coordinator._cleanup_connection_worker(
            worker, report_unreported=True, thread_exited=True
        ))
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertEqual(port.close_calls, 1)
        self.assertLess(self.events.index("close"), self.events.index("unbind"))
        self.app.processEvents()
        flush_deferred_deletes()
        self.assertNotIn("result", self.events)
        self.assertNotIn("finished", self.events)
        self.assertEqual(port.close_calls, 1)
        self.worker_ref = weakref.ref(worker)
        self.signals_ref = weakref.ref(worker.signals)
        self.assert_worker_destroyed(worker)
        del worker
        self.assert_worker_released()

    def test_stop_discards_queued_result_message_and_finished_before_cleanup(self):
        port = _Port(self.events)
        worker = self._start(connect_factory=lambda _run: port, sleep_fn=lambda _: None)
        self.assertTrue(worker.wait(5000))
        self.assertNotIn("result", self.events)  # GUI 尚未处理排队结果
        self.assertTrue(self.coordinator.stop_instrument_worker(5000))
        self.app.processEvents()
        flush_deferred_deletes()

        self.assertNotIn("result", self.events)
        self.assertNotIn("finished", self.events)
        self.assertEqual(self._logs(), [])
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(self.coordinator.instrument_worker)
        self.worker_ref = weakref.ref(worker)
        self.signals_ref = weakref.ref(worker.signals)
        self.assert_worker_destroyed(worker)
        del worker
        self.assert_worker_released()

    def test_stop_discards_queued_error_and_message_before_cleanup(self):
        box = {}

        def fail_connect(_run):
            box["worker"].emit_message("connecting")
            raise RuntimeError("connect failed")

        def factory(run):
            worker = InstrumentWorker(run, connect_factory=fail_connect, sleep_fn=lambda _: None)
            box["worker"] = worker
            self.workers.append(worker)
            return worker

        self.coordinator._instrument_worker_factory = factory
        self.assertTrue(self.coordinator._finalization._start_connection_worker(self.run, self.window_bind))
        worker = box["worker"]
        self.assertTrue(worker.wait(5000))
        self.assertTrue(self.coordinator.stop_instrument_worker(5000))
        self.app.processEvents()
        flush_deferred_deletes()

        self.assertNotIn("error", self.events)
        self.assertEqual(self._logs(), [])
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIsNone(self.coordinator.instrument_worker)
        self.assert_worker_destroyed(worker)

    def test_stop_timeout_keeps_binding_and_retry_releases_worker(self):
        started, release = Event(), Event()
        port = _Port(self.events)

        def connect(_run):
            started.set()
            if not release.wait(5000):
                raise RuntimeError("test release timed out")
            return port

        worker = self._start(connect_factory=connect, sleep_fn=lambda _: None)
        self.assertTrue(started.wait(5000))
        self.assertFalse(self.coordinator.stop_instrument_worker(0))
        self.assertIs(self.coordinator.instrument_worker, worker)
        self.assertIsNotNone(self.coordinator._connection_cleanup)
        worker.signals.message.emit("late while bound")
        QTest.qWait(10)
        try:
            self.assertFalse(any(event.endswith("late while bound") for event in self._logs()), self.events)
        finally:
            release.set()
        self.assertTrue(worker.wait(5000))
        self.assertTrue(self.coordinator.stop_instrument_worker(5000))
        self.app.processEvents()
        flush_deferred_deletes()
        self.assertNotIn("stopped", self.events)
        self.assertEqual(port.close_calls, 1)
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIsNone(self.coordinator.instrument_worker)
        self.assert_worker_destroyed(worker)

    def test_stop_timeout_discards_queued_result_after_real_thread_exit(self):
        ready, release = Event(), Event()
        port = _Port(self.events)

        class PauseAfterResult(InstrumentWorker):
            def run(self):
                super().run()
                ready.set()
                release.wait(5)

        def factory(run):
            worker = PauseAfterResult(
                run, connect_factory=lambda _run: port, sleep_fn=lambda _: None
            )
            self.workers.append(worker)
            return worker

        self.coordinator._instrument_worker_factory = factory
        self.assertTrue(self.coordinator._finalization._start_connection_worker(self.run, self.window_bind))
        worker = self.workers[-1]
        try:
            self.assertTrue(ready.wait(5))
            self.assertFalse(self.coordinator.stop_instrument_worker(0))
            release.set()
            self.assertTrue(worker.wait(5000))
            self.app.processEvents()
            self.assertNotIn("result", self.events)
            self.assertIs(self.coordinator.state, RunFlowState.FINALIZING)
            self.assertEqual(port.close_calls, 0)
            self.assertTrue(self.coordinator.stop_instrument_worker(5000))
            self.app.processEvents()
            self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
            self.assertEqual(port.close_calls, 1)
        finally:
            release.set()

    def test_cancel_while_connecting_settles_pending_once_after_thread_exit(self):
        started, release = Event(), Event()
        port = _Port(self.events)
        self.coordinator.prepared_run = None
        self.coordinator._reconnecting = False
        self.coordinator._stage_pending_run(self.run, created_here=False)
        settled = []
        self.coordinator.add_finalization_settled_observer(lambda: settled.append(True))

        def connect(_run):
            started.set()
            release.wait(5)
            return port

        worker = self._start(connect_factory=connect, sleep_fn=lambda _: None)
        try:
            self.assertTrue(started.wait(5))
            self.assertTrue(self.coordinator.request_connection_cancel())
            self.app.processEvents()
            self.assertTrue(self.coordinator.has_pending_run())
            self.assertEqual(settled, [])
        finally:
            release.set()
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(self.coordinator.instrument_worker)
        self.assertFalse(self.coordinator.has_pending_run())
        self.assertFalse(self.coordinator.connection_cancelling)
        self.assertIs(self.coordinator.state, RunFlowState.CONFIGURING)
        self.assertEqual(settled, [True])

    def test_unreported_connection_exit_compensates_once_and_notifies_window(self):
        restored = []
        self.coordinator.add_finalization_settled_observer(lambda: restored.append(True))

        class SilentWorker(InstrumentWorker):
            def run(self):
                self.emit_message("silent failure")

        def factory(run):
            worker = SilentWorker(run, connect_factory=lambda _run: None)
            self.workers.append(worker)
            return worker

        self.coordinator._instrument_worker_factory = factory
        self.assertTrue(self.coordinator._finalization._start_connection_worker(self.run, self.window_bind))
        worker = self.workers[-1]
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        flush_deferred_deletes()

        self.assertEqual(restored, [True])
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIsNone(self.coordinator.instrument_worker)

    def test_recovery_failure_finishes_on_real_thread_without_business_finished(self):
        stale = _Port(self.events)
        self.coordinator._instrument_ports.remember_unreleased_port(stale, run=self.run)
        self.coordinator._state = RunFlowState.MANUAL_CLEANUP_REQUIRED

        def fail_connect(_run):
            raise OSError("offline")

        self.coordinator._instrument_recovery_worker_factory = lambda run: InstrumentRecoveryWorker(
            run, connect_factory=fail_connect
        )
        self.assertTrue(self.coordinator.start_instrument_recovery())
        worker = self.coordinator.instrument_recovery_worker
        self.workers.append(worker)
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        flush_deferred_deletes()

        self.assertIsNone(self.coordinator.instrument_recovery_worker)
        self.assertFalse(self.coordinator.instrument_recovery_in_progress())
        self.assertIs(self.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assert_worker_destroyed(worker)

    def test_recovery_success_waits_for_real_thread_exit_before_reconnect(self):
        ready, release = Event(), Event()
        recovered = _Port(self.events)
        stale = _Port(self.events)
        self.coordinator._instrument_ports.remember_unreleased_port(stale, run=self.run)
        self.coordinator._state = RunFlowState.MANUAL_CLEANUP_REQUIRED

        class PauseAfterSuccess(InstrumentRecoveryWorker):
            def run(self):
                super().run()
                ready.set()
                release.wait(5)

        self.coordinator._instrument_recovery_worker_factory = lambda run: PauseAfterSuccess(
            run, connect_factory=lambda _run: recovered
        )
        self.assertTrue(self.coordinator.start_instrument_recovery())
        worker = self.coordinator.instrument_recovery_worker
        self.workers.append(worker)
        try:
            self.assertTrue(ready.wait(5))
            self.app.processEvents()
            self.assertIs(self.coordinator.instrument_recovery_worker, worker)
            self.assertTrue(self.coordinator.instrument_recovery_in_progress())
            self.assertIs(self.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
            release.set()
            self.assertTrue(worker.wait(5000))
            self.app.processEvents()
            self.assertIsNone(self.coordinator.instrument_recovery_worker)
            self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        finally:
            release.set()

    def test_stopped_recovery_failure_notifies_once_after_real_thread_exit(self):
        started, release = Event(), Event()
        stale = _Port(self.events)
        self.coordinator._instrument_ports.remember_unreleased_port(stale, run=self.run)
        self.coordinator._state = RunFlowState.MANUAL_CLEANUP_REQUIRED
        settled = []
        self.coordinator.add_instrument_recovery_settled_observer(lambda: settled.append(True))

        def connect(_run):
            started.set()
            release.wait(5)
            raise OSError("recovery stopped")

        self.coordinator._instrument_recovery_worker_factory = lambda run: InstrumentRecoveryWorker(
            run, connect_factory=connect
        )
        self.assertTrue(self.coordinator.start_instrument_recovery())
        worker = self.coordinator.instrument_recovery_worker
        self.workers.append(worker)
        try:
            self.assertTrue(started.wait(5))
            self.assertFalse(self.coordinator.stop_instrument_worker(0))
            self.assertEqual(settled, [])
            release.set()
            self.assertTrue(worker.wait(5000))
            self.assertTrue(self.coordinator.stop_instrument_worker(5000))
            self.assertEqual(settled, [True])
            self.assertIsNone(self.coordinator.instrument_recovery_worker)
            self.assertIs(self.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self.app.processEvents()
            flush_deferred_deletes()
            self.assert_worker_destroyed(worker)
        finally:
            release.set()

    def test_failed_start_cleanup_retries_without_delivering_late_callbacks(self):
        cleanup_calls = []

        def fail_start():
            raise RuntimeError("start failed")

        def flaky_cleanup():
            cleanup_calls.append("cleanup")
            if len(cleanup_calls) == 1:
                raise OSError("cleanup failed")

        def factory(run):
            worker = InstrumentWorker(run, connect_factory=lambda _run: None)
            worker.start = fail_start
            self.workers.append(worker)
            return worker

        def bind(worker):
            unbind = self.binding.bind(worker)

            def cleanup():
                # 模拟真实 binding 已解绑后，外围资源清理才失败的路径。
                unbind()
                flaky_cleanup()

            return cleanup

        self.coordinator._instrument_worker_factory = factory
        self.assertFalse(self.coordinator._finalization._start_connection_worker(self.run, bind))
        worker = self.coordinator.instrument_worker
        self.assertIsNotNone(worker)
        self.assertIs(self.coordinator.state, RunFlowState.FINALIZING)

        # 生命周期已失效，即使绑定 cleanup 未完成也不能再投递业务回调。
        worker.signals.result.emit(object())
        worker.signals.finished.emit()
        worker.signals.error.emit("late error")
        worker.signals.message.emit("late message")
        self.app.processEvents()
        self.assertNotIn("result", self.events)
        self.assertNotIn("finished", self.events)
        self.assertNotIn("error", self.events)
        self.assertEqual(self._logs(), [])

        self.assertTrue(self.coordinator.stop_instrument_worker(5000))
        self.assertIsNone(self.coordinator.instrument_worker)
        self.assertEqual(cleanup_calls, ["cleanup", "cleanup"])
        flush_deferred_deletes()
        self.assert_worker_destroyed(worker)
        self.worker_ref = weakref.ref(worker)
        self.signals_ref = weakref.ref(worker.signals)
        del worker
        self.assert_worker_released()

    def test_blocked_connection_keeps_gui_event_loop_responsive(self):
        started, release = Event(), Event()
        port = _Port(self.events)
        heartbeats = []

        def connect(_run):
            started.set()
            if not release.wait(5000):
                raise RuntimeError("test release timed out")
            return port

        self._start(connect_factory=connect, sleep_fn=lambda _: None)
        try:
            self.assertTrue(started.wait(5000))
            self.assertTrue(self.coordinator.instrument_worker.isRunning())
            timer = QTimer()
            timer.setInterval(0)
            timer.timeout.connect(lambda: heartbeats.append(True))
            loop = QEventLoop()
            timer.timeout.connect(loop.quit)
            self.addCleanup(timer.stop)
            timer.start()
            loop.exec()
            self.assertEqual(heartbeats, [True])
            self.assertIs(self.coordinator.state, RunFlowState.FINALIZING)
        finally:
            release.set()
        self.assertTrue(self.coordinator.instrument_worker.wait(5000))
        self.app.processEvents()
        flush_deferred_deletes()
        self.assertIs(self.coordinator.instrument_ctrl, port)
        self.assertIs(self.coordinator.state, RunFlowState.CONNECTED)
        self.assertEqual(port.close_calls, 0)


if __name__ == "__main__":
    unittest.main()
