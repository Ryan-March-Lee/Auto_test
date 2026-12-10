import unittest
from types import SimpleNamespace

from presentation.qt.instrument_worker_manager import InstrumentWorkerManager
from presentation.qt.worker_lifecycle import WorkerLifecycleCoordinator


class _Signal:
    def __init__(self, name, events):
        self.name = name
        self.events = events
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def disconnect(self, callback=None):
        self.events.append(("disconnect", self.name))
        if callback is None:
            self.callbacks.clear()
        else:
            self.callbacks = [item for item in self.callbacks if item is not callback]

    def emit(self, *args):
        for callback in tuple(self.callbacks):
            callback(*args)


class _Worker:
    def __init__(self, events, *, name="worker"):
        self.events = events
        self.name = name
        self.signals = SimpleNamespace(
            **{
                signal: _Signal(f"{name}.{signal}", events)
                for signal in ("result", "error", "stopped", "finished", "message")
            }
        )
        self.finished = _Signal(f"{name}.thread_finished", events)
        self.started = False
        self.running = False
        self.wait_result = True
        self.start_error = ""
        self.stop_calls = 0
        self.unreleased_port = None
        self.handoff_port = None
        self.succeeded = False
        self.error_message = ""

    def start(self):
        if self.start_error:
            raise RuntimeError(self.start_error)
        self.started = True
        self.running = True

    def isRunning(self):
        return self.running

    def stop(self):
        self.stop_calls += 1

    def wait(self, _timeout_ms):
        if self.wait_result:
            self.running = False
        return self.wait_result

    def take_handoff_port(self):
        port, self.handoff_port = self.handoff_port, None
        return port


class InstrumentWorkerManagerTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.adopted = []
        self.closed = []
        self.recovery_results = []
        self.unreported = []
        self.connection_workers = []
        self.recovery_workers = []

        def connection_factory(_run):
            worker = _Worker(self.events, name=f"connection-{len(self.connection_workers)}")
            self.connection_workers.append(worker)
            return worker

        def recovery_factory(_run):
            worker = _Worker(self.events, name=f"recovery-{len(self.recovery_workers)}")
            self.recovery_workers.append(worker)
            return worker

        self.manager = InstrumentWorkerManager(
            connection_worker_factory=connection_factory,
            recovery_worker_factory=recovery_factory,
            log=lambda message: self.events.append(("log", message)),
            warn=lambda title, message: self.events.append(("warn", title, message)),
            adopt_unreleased_port=lambda port, run=None: self.adopted.append(port),
            close_handoff_port=lambda port, run=None: self.closed.append((port, run)),
            on_connection_unreported=lambda: self.unreported.append(True),
            on_recovery_finished=lambda error, run: self.recovery_results.append(error),
        )

    def _start_connection(self, cleanup=None):
        return self.manager.start_connection(object(), lambda _worker: cleanup)

    def test_connection_cleanup_adopts_and_closes_ports_before_unbind(self):
        worker = _Worker(self.events)
        worker.unreleased_port = "unreleased"
        worker.handoff_port = "handoff"
        self.manager.connection_worker = worker
        self.manager.connection_cleanup = lambda: self.events.append(("cleanup",))
        self.manager._connection_thread_lifecycle = WorkerLifecycleCoordinator(
            {}, lambda: None
        )
        self.manager._connection_thread_lifecycle.bind(worker)

        self.assertTrue(self.manager.cleanup_connection(worker, thread_exited=True))

        self.assertEqual(self.adopted, ["unreleased"])
        self.assertEqual(self.closed, [("handoff", None)])
        self.assertIsNone(worker.unreleased_port)
        self.assertIsNone(worker.handoff_port)
        cleanup_index = self.events.index(("cleanup",))
        disconnect_index = next(
            index for index, event in enumerate(self.events)
            if event == ("disconnect", "worker.thread_finished")
        )
        self.assertLess(cleanup_index, disconnect_index)
        self.assertIsNone(self.manager.connection_worker)
        self.assertIsNone(self.manager.connection_cleanup)

    def test_handoff_cleanup_preserves_the_worker_run_identity(self):
        worker = _Worker(self.events)
        run = object()
        worker.prepared_run = run
        worker.handoff_port = "port"
        self.manager.connection_worker = worker

        self.assertTrue(self.manager.cleanup_connection(worker, thread_exited=True))
        self.assertEqual(self.closed, [("port", run)])

    def test_running_connection_is_retained_until_thread_exit(self):
        worker = _Worker(self.events)
        worker.running = True
        self.manager.connection_worker = worker

        self.assertFalse(self.manager.cleanup_connection(worker))

        self.assertIs(self.manager.connection_worker, worker)
        self.assertEqual(self.closed, [])

    def test_cleanup_failure_keeps_binding_state_for_retry(self):
        worker = _Worker(self.events)
        self.manager.connection_worker = worker
        calls = []

        def flaky_cleanup():
            calls.append("cleanup")
            if len(calls) == 1:
                raise OSError("cleanup failed")

        self.manager.connection_cleanup = flaky_cleanup
        with self.assertRaises(OSError):
            self.manager.cleanup_connection(worker, thread_exited=True)

        self.assertIs(self.manager.connection_worker, worker)
        self.assertTrue(self.manager.connection_cleanup_pending)
        self.assertIsNone(self.manager.connection_thread_lifecycle)
        self.assertTrue(self.manager.cleanup_connection(worker, thread_exited=True))
        self.assertIsNone(self.manager.connection_worker)
        self.assertFalse(self.manager.connection_cleanup_pending)

    def test_real_thread_finish_requests_unreported_compensation_once(self):
        self.manager.start_connection(object())
        worker = self.manager.connection_worker
        worker.running = False

        worker.finished.emit()
        worker.finished.emit()

        self.assertEqual(self.unreported, [True])
        self.assertIsNone(self.manager.connection_worker)

    def test_cancel_requests_worker_stop_without_clearing_it(self):
        self.assertTrue(self._start_connection())
        worker = self.manager.connection_worker

        self.assertTrue(self.manager.request_connection_stop())

        self.assertEqual(worker.stop_calls, 1)
        self.assertIs(self.manager.connection_worker, worker)

    def test_stop_timeout_keeps_worker_then_retry_discards_handoff(self):
        self.assertTrue(self._start_connection())
        worker = self.manager.connection_worker
        worker.handoff_port = "port"
        worker.wait_result = False

        self.assertFalse(self.manager.stop(0))
        self.assertIs(self.manager.connection_worker, worker)
        self.assertEqual(worker.stop_calls, 1)

        worker.wait_result = True
        self.assertTrue(self.manager.stop(100))
        self.assertEqual(self.closed, [("port", None)])
        self.assertEqual(self.unreported, [True])
        self.assertIsNone(self.manager.connection_worker)

    def test_failed_start_retains_worker_until_cleanup_retry_succeeds(self):
        worker = _Worker(self.events)
        worker.start_error = "start failed"
        self.manager.connection_worker_factory = lambda _run: worker
        calls = []

        def flaky_cleanup():
            calls.append("cleanup")
            if len(calls) == 1:
                raise OSError("cleanup failed")

        self.assertFalse(self._start_connection(flaky_cleanup))
        self.assertIs(self.manager.connection_worker, worker)
        self.assertTrue(self.manager.connection_cleanup_pending)

        self.assertTrue(self.manager.stop(100))
        self.assertEqual(calls, ["cleanup", "cleanup"])
        self.assertIsNone(self.manager.connection_worker)

    def test_recovery_failure_adopts_port_and_reports_error_to_coordinator(self):
        self.assertTrue(self.manager.start_recovery(object()))
        worker = self.manager.recovery_worker
        worker.unreleased_port = "new-port"
        worker.signals.error.emit("cleanup failed")
        worker.running = False
        worker.finished.emit()

        self.assertEqual(self.adopted, ["new-port"])
        self.assertEqual(self.recovery_results, ["cleanup failed"])
        self.assertIsNone(self.manager.recovery_worker)

    def test_late_recovery_callbacks_cannot_change_a_new_worker(self):
        self.assertTrue(self.manager.start_recovery(object()))
        old = self.manager.recovery_worker
        old.signals.result.emit(True)
        old.signals.finished.emit()
        old.running = False
        old.finished.emit()
        self.assertTrue(self.manager.start_recovery(object()))
        current = self.manager.recovery_worker

        old.signals.error.emit("late error")
        old.signals.result.emit(True)
        old.signals.finished.emit()
        old.finished.emit()

        self.assertIs(self.manager.recovery_worker, current)
        self.assertEqual(self.manager.recovery_error, "")
        current.signals.result.emit(True)
        current.signals.finished.emit()
        current.running = False
        current.finished.emit()
        self.assertEqual(self.recovery_results, ["", ""])

    def test_recovery_business_finish_waits_for_real_thread_exit(self):
        self.assertTrue(self.manager.start_recovery(object()))
        worker = self.manager.recovery_worker
        worker.signals.result.emit(True)
        worker.signals.finished.emit()

        self.assertIs(self.manager.recovery_worker, worker)
        self.assertEqual(self.recovery_results, [])
        worker.running = False
        worker.finished.emit()
        self.assertIsNone(self.manager.recovery_worker)
        self.assertEqual(self.recovery_results, [""])

    def test_recovery_exception_uses_thread_facts_without_business_finished(self):
        self.assertTrue(self.manager.start_recovery(object()))
        worker = self.manager.recovery_worker
        worker.error_message = "cleanup failed"
        worker.running = False
        worker.finished.emit()

        self.assertEqual(self.recovery_results, ["cleanup failed"])
        self.assertIsNone(self.manager.recovery_worker)

    def test_prepare_connection_refuses_to_replace_running_worker(self):
        self.assertTrue(self._start_connection())
        worker = self.manager.connection_worker

        self.assertFalse(self.manager.prepare_connection())
        self.assertIs(self.manager.connection_worker, worker)

    def test_stop_timeout_keeps_discard_intent_until_cleanup(self):
        self.assertTrue(self._start_connection())
        worker = self.manager.connection_worker
        worker.handoff_port = "port"
        worker.wait_result = False
        self.assertFalse(self.manager.stop(0))
        self.assertTrue(self.manager.connection_shutdown_requested)
        worker.wait_result = True
        self.assertTrue(self.manager.stop(100))
        self.assertFalse(self.manager.connection_shutdown_requested)

    def test_stop_recovery_uses_thread_facts_not_queued_result(self):
        self.assertTrue(self.manager.start_recovery(object()))
        worker = self.manager.recovery_worker
        worker.running = False
        worker.succeeded = False

        # GUI 队列中尚未投递的 result=True 不能覆盖线程对象的失败事实。
        worker.signals.result.emit(True)
        self.assertTrue(self.manager.stop(100))

        self.assertEqual(
            self.recovery_results,
            ["仪器恢复线程未返回明确的安全清理结果"],
        )
        self.assertIsNone(self.manager.recovery_worker)


if __name__ == "__main__":
    unittest.main()
