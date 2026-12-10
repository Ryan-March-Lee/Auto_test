import os
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from presentation.qt.worker_lifecycle import WorkerLifecycleCoordinator
from presentation.qt.workers import (
    AmplifierWorker,
    BaseWorker,
    CableLossWorker,
    DriverMappingWorker,
    InstrumentWorker,
)
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import flush_deferred_deletes


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in tuple(self.slots):
            slot(*args)


class _Worker:
    def __init__(self, *, thread_signal=True):
        self.signals = type("Signals", (), {})()
        self.signals.progress = _Signal()
        self.signals.message = _Signal()
        self.signals.finished = _Signal()
        if thread_signal:
            self.finished = _Signal()


class WorkerLifecycleCoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if not isinstance(cls.app, QApplication):
            raise RuntimeError("UI tests require an existing QApplication")

    def _assert_worker_owns_signals_until_deleted(self, worker):
        self.addCleanup(self._delete_worker, worker)
        signals = worker.signals
        self.assertIs(signals.parent(), worker)
        self.assertEqual(signals.thread(), self.app.thread())
        self.assertEqual(worker.thread(), self.app.thread())
        worker.deleteLater()
        flush_deferred_deletes()
        self.assertFalse(isValid(worker))
        self.assertFalse(isValid(signals))

    @staticmethod
    def _delete_worker(worker):
        if isValid(worker):
            worker.deleteLater()
            flush_deferred_deletes()

    def test_worker_owns_signals_and_deletion_invalidates_them(self):
        self._assert_worker_owns_signals_until_deleted(BaseWorker())

    def test_every_measurement_worker_inherits_signals_ownership(self):
        prepared_run = contract_run()
        workers = (
            InstrumentWorker(prepared_run, connect_factory=Mock()),
            CableLossWorker(prepared_run=prepared_run, measurement_factory=Mock()),
            DriverMappingWorker(prepared_run=prepared_run, measurement_factory=Mock()),
            AmplifierWorker(prepared_run=prepared_run, measurement_factory=Mock()),
        )
        for worker in workers:
            with self.subTest(worker=type(worker).__name__):
                self._assert_worker_owns_signals_until_deleted(worker)

    def test_binds_optional_worker_signals_and_thread_finished(self):
        events = []
        coordinator = WorkerLifecycleCoordinator(
            {"progress": events.append, "message": lambda _: events.append("message")},
            lambda: events.append("thread"),
        )
        worker = _Worker()
        coordinator.bind(worker)
        worker.signals.progress.emit(10)
        worker.finished.emit()
        self.assertEqual(events, [10, "thread"])

    def test_disconnect_is_idempotent_and_rebinding_does_not_duplicate_slots(self):
        events = []
        coordinator = WorkerLifecycleCoordinator({"progress": events.append}, lambda: None)
        worker = _Worker()
        coordinator.bind(worker)
        coordinator.bind(worker)
        worker.signals.progress.emit(10)
        self.assertEqual(events, [10])
        coordinator.disconnect()
        coordinator.disconnect()
        worker.signals.progress.emit(20)
        self.assertEqual(events, [10])

    def test_disconnect_continues_after_one_signal_failure(self):
        events = []
        coordinator = WorkerLifecycleCoordinator({"progress": events.append}, lambda: None)
        worker = _Worker()
        coordinator.bind(worker)
        original = worker.signals.progress.disconnect
        worker.signals.progress.disconnect = lambda _slot: (_ for _ in ()).throw(RuntimeError("gone"))
        coordinator.disconnect()
        self.assertEqual(worker.signals.message.slots, [])
        worker.signals.progress.disconnect = original
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
