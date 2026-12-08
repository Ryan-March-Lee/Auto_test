"""PG-03 B：真实连接线程、排队业务信号与确定性收尾。"""

import gc
import os
import unittest
import weakref
from threading import Event
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from presentation.qt.application_coordinator import ApplicationCoordinator, RunFlowState
from presentation.qt.connection_worker_binding import ConnectionWorkerBinding
from presentation.qt.workers import InstrumentWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import flush_deferred_deletes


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
            instrument_worker_factory=InstrumentWorker,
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
        self.assertTrue(self.coordinator._start_connection_worker(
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
        signals = worker.signals
        flush_deferred_deletes()
        self.assertFalse(isValid(signals))
        worker_ref = weakref.ref(worker)
        signals_ref = weakref.ref(signals)
        self.workers.clear()
        del worker, signals
        gc.collect()
        self.assertIsNone(worker_ref())
        self.assertIsNone(signals_ref())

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
        self.assertTrue(self.coordinator._start_connection_worker(self.run, self.window_bind))
        worker = box["worker"]
        self.assertTrue(worker.wait(5000))
        self.assertTrue(self.coordinator.stop_instrument_worker(5000))
        self.app.processEvents()
        flush_deferred_deletes()

        self.assertNotIn("error", self.events)
        self.assertEqual(self._logs(), [])
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIsNone(self.coordinator.instrument_worker)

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
            self.assertEqual(sum(event.endswith("late while bound") for event in self._logs()), 1, self.events)
        finally:
            release.set()
        self.assertTrue(worker.wait(5000))
        self.assertTrue(self.coordinator.stop_instrument_worker(5000))
        self.app.processEvents()
        self.assertNotIn("stopped", self.events)
        self.assertEqual(port.close_calls, 1)
        self.assertIs(self.coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIsNone(self.coordinator.instrument_worker)
        signals = worker.signals
        flush_deferred_deletes()
        self.assertFalse(isValid(signals))


if __name__ == "__main__":
    unittest.main()
