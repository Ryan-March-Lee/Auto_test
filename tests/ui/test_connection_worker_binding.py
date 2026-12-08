import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from presentation.qt.application_coordinator import RunFlowState
from presentation.qt.connection_worker_binding import ConnectionWorkerBinding
from presentation.qt.workers import WorkerSignals
from tests.support.qt_cleanup import flush_deferred_deletes


class _Window(QObject):
    def __init__(self):
        super().__init__()
        self.coordinator = SimpleNamespace(instrument_worker=None)
        self.events = []

    def on_instrument_controller_ready(self, port):
        self.events.append(("result", port))

    def on_instrument_connected(self):
        self.events.append(("finished",))

    def on_instrument_stopped(self, reason):
        self.events.append(("stopped", reason))

    def on_instrument_error(self, message):
        self.events.append(("error", message))

    def add_log_message(self, message):
        self.events.append(("message", message))

    def _restore_test_config_page(self):
        self.events.append(("restore",))


class _Worker(QObject):
    def __init__(self):
        super().__init__()
        self.signals = WorkerSignals(self)
        self.handoff = None

    def take_handoff_port(self):
        port, self.handoff = self.handoff, None
        return port


class ConnectionWorkerBindingTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.window = _Window()
        self.binding = ConnectionWorkerBinding(self.window)

    def tearDown(self):
        self.binding.unbind()
        self.window.deleteLater()
        flush_deferred_deletes()

    def _emit_all(self, worker):
        worker.handoff = "port"
        worker.signals.result.emit("port")
        worker.signals.finished.emit()
        worker.signals.stopped.emit("stop")
        worker.signals.error.emit("error")
        worker.signals.message.emit("message")

    def test_repeated_bind_does_not_duplicate_callbacks(self):
        worker = self.window.coordinator.instrument_worker = _Worker()
        self.binding.bind(worker)
        self.binding.bind(worker)
        self._emit_all(worker)
        self.assertEqual([event[0] for event in self.window.events],
                         ["result", "finished", "stopped", "error", "message"])

    def test_switch_discards_all_five_signals_from_old_worker(self):
        old = _Worker()
        new = self.window.coordinator.instrument_worker = _Worker()
        self.binding.bind(old)
        self.binding.bind(new)
        self.window.coordinator.instrument_worker = new
        self._emit_all(old)
        self.assertEqual(self.window.events, [])
        self._emit_all(new)
        self.assertEqual([event[0] for event in self.window.events],
                         ["result", "finished", "stopped", "error", "message"])

    def test_unbind_is_idempotent_and_old_worker_cannot_unbind_new_worker(self):
        old = _Worker()
        new = _Worker()
        self.binding.bind(old)
        self.binding.unbind(old)
        self.binding.unbind(old)
        self._emit_all(old)
        self.assertEqual(self.window.events, [])

        self.window.coordinator.instrument_worker = new
        cleanup = self.binding.bind(new)
        self.binding.unbind(old)
        self._emit_all(new)
        self.assertEqual(len(self.window.events), 5)
        cleanup()
        cleanup()
        self._emit_all(new)
        self.assertEqual(len(self.window.events), 5)

    def test_recovery_finished_uses_lifecycle_and_restores_page_once(self):
        worker = _Worker()
        coordinator = self.window.coordinator
        coordinator.state = RunFlowState.MANUAL_CLEANUP_REQUIRED
        coordinator.instrument_recovery_worker = worker
        coordinator.start_instrument_recovery = lambda: True

        self.binding.recover_instrument_connection()
        self.assertEqual(self.window.events, [("restore",)])

        worker.signals.finished.emit()
        self.assertEqual(self.window.events, [("restore",), ("restore",)])

        # 完成回调消费后必须解绑，迟到重复 finished 不再触发窗口动作。
        worker.signals.finished.emit()
        self.assertEqual(self.window.events, [("restore",), ("restore",)])


if __name__ == "__main__":
    unittest.main()
