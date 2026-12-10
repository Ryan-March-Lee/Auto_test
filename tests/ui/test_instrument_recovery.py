import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.workers import InstrumentRecoveryWorker
from tests.contract_doubles import contract_run
from tests.support.runtime_factories import coordinator_factory_kwargs


class _Signal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def disconnect(self, callback=None):
        if callback is None:
            self.callbacks.clear()
        else:
            self.callbacks = [item for item in self.callbacks if item is not callback]

    def emit(self, *args):
        for callback in tuple(self.callbacks):
            callback(*args)


class _RecoveryWorker:
    def __init__(self, *, port=None, error="", close_errors=()):
        self.signals = SimpleNamespace(
            result=_Signal(), error=_Signal(), stopped=_Signal(),
            finished=_Signal(), message=_Signal(),
        )
        self.finished = _Signal()
        self.unreleased_port = None
        self.succeeded = False
        self.error_message = ""
        self.port = port
        self.error = error
        self.close_errors = close_errors
        self.started = False
        self.finish_immediately = True

    def start(self):
        self.started = True
        if not self.finish_immediately:
            return
        if self.error:
            self.error_message = self.error
            self.signals.error.emit(self.error)
        elif self.close_errors:
            self.unreleased_port = self.port
            self.error_message = "cleanup failed"
            self.signals.error.emit(self.error_message)
        else:
            self.succeeded = True
            self.signals.result.emit(True)
        self.signals.finished.emit()
        self.finished.emit()

    def isRunning(self):
        return self.started and not self.succeeded and not self.error_message

    def stop(self):
        pass

    def wait(self, timeout_ms=None):
        return True


class InstrumentRecoveryWorkerTests(unittest.TestCase):
    def test_worker_connects_and_cleans_without_handing_off_a_port(self):
        class Port:
            def __init__(self):
                self.close_calls = []

            def close_all(self, *, close_rf=False):
                self.close_calls.append(close_rf)
                return []

        port = Port()
        worker = InstrumentRecoveryWorker(contract_run(), connect_factory=lambda _run: port)
        results = []
        worker.signals.result.connect(results.append)

        worker.run()

        self.assertTrue(worker.succeeded)
        self.assertEqual(results, [True])
        self.assertEqual(port.close_calls, [True])
        self.assertIsNone(worker.unreleased_port)

    def test_worker_confirms_rf_state_before_releasing_the_new_session(self):
        class Port:
            def __init__(self):
                self.calls = []

            def rf_output_off(self):
                self.calls.append("rf_off")

            def confirm_rf_off(self):
                self.calls.append("confirm")

            def close_all(self, *, close_rf=False):
                self.calls.append(("close", close_rf))
                return []

        port = Port()
        worker = InstrumentRecoveryWorker(contract_run(), connect_factory=lambda _run: port)

        worker.run()

        self.assertTrue(worker.succeeded)
        self.assertEqual(port.calls, ["rf_off", "confirm", ("close", False)])

    def test_worker_retains_the_new_port_when_cleanup_is_unconfirmed(self):
        class Port:
            def close_all(self, *, close_rf=False):
                return [RuntimeError("RF unknown")]

        port = Port()
        worker = InstrumentRecoveryWorker(contract_run(), connect_factory=lambda _run: port)
        errors = []
        worker.signals.error.connect(errors.append)

        worker.run()

        self.assertFalse(worker.succeeded)
        self.assertIs(worker.unreleased_port, port)
        self.assertIn("安全清理未确认", errors[0])


class InstrumentRecoveryCoordinatorTests(unittest.TestCase):
    def _coordinator(self, worker):
        controller = Mock()
        controller.is_busy = False
        controller.state.is_active = False
        coordinator = ApplicationCoordinator(
            controller=controller,
            gui_data_service=Mock(),
            config_path="config.json",
            log=lambda _message: None,
            warn=lambda _title, _message: None,
            error=lambda _message: None,
            **coordinator_factory_kwargs(
                instrument_recovery_worker_factory=lambda _run: worker,
            ),
        )
        coordinator.prepared_run = object()
        coordinator._state = RunFlowState.MANUAL_CLEANUP_REQUIRED
        return coordinator

    def test_successful_recovery_clears_stale_ports_and_preserves_the_run(self):
        stale = Mock()
        stale.close_all.return_value = []
        worker = _RecoveryWorker()
        coordinator = self._coordinator(worker)
        coordinator._instrument_ports.remember_unreleased_port(stale, run=coordinator.prepared_run)
        run = coordinator.prepared_run

        self.assertTrue(coordinator.start_instrument_recovery())

        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.prepared_run, run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertFalse(coordinator.instrument_recovery_in_progress())
        stale.close_all.assert_called_once_with(close_rf=True)
        coordinator.controller.set_measurement_port.assert_not_called()

    def test_failed_recovery_keeps_old_and_new_ports_blocked(self):
        stale = Mock()
        stale.close_all.return_value = []
        new_port = Mock()
        worker = _RecoveryWorker(port=new_port, close_errors=(RuntimeError("offline"),))
        coordinator = self._coordinator(worker)
        coordinator._instrument_ports.remember_unreleased_port(stale, run=coordinator.prepared_run)
        warnings = []
        coordinator._warn = lambda title, message: warnings.append((title, message))
        restored = []
        coordinator.add_instrument_recovery_settled_observer(lambda: restored.append(True))

        self.assertTrue(coordinator.start_instrument_recovery())

        self.assertEqual(restored, [True])
        self.assertEqual(coordinator.unreleased_port_count(), 2)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertFalse(coordinator.instrument_recovery_in_progress())
        self.assertEqual(warnings[0][0], "恢复仪器连接失败")

    def test_missing_recovery_result_never_clears_the_safety_block(self):
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        coordinator._instrument_ports.remember_unreleased_port(Mock(), run=coordinator.prepared_run)
        self.assertTrue(coordinator.start_instrument_recovery())

        worker.signals.finished.emit()
        worker.finished.emit()

        self.assertEqual(coordinator.unreleased_port_count(), 1)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_recovery_cannot_use_unknown_port_source(self):
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        coordinator._unreleased_ports = [Mock()]
        self.assertFalse(coordinator.start_instrument_recovery())
        self.assertFalse(worker.started)

    def test_recovery_uses_the_port_run_instead_of_the_committed_run(self):
        selected = []
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        other = object()
        coordinator._instrument_ports.remember_unreleased_port(Mock(), run=other)
        coordinator._instrument_recovery_worker_factory = lambda run: selected.append(run) or worker
        self.assertTrue(coordinator.start_instrument_recovery())
        self.assertEqual(selected, [other])
        self.assertIsNot(selected[0], coordinator.prepared_run)

    def test_successful_recovery_preserves_ports_from_another_run(self):
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        current = coordinator.prepared_run
        stale = Mock()
        stale.close_all.return_value = []
        coordinator._instrument_ports.remember_unreleased_port(stale, run=current)

        self.assertTrue(coordinator.start_instrument_recovery())
        other = Mock()
        other.close_all.return_value = [OSError("still unconfirmed")]
        coordinator._instrument_ports.remember_unreleased_port(other, run=object())
        worker.succeeded = True
        worker.signals.result.emit(True)
        worker.signals.finished.emit()
        worker.finished.emit()

        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertEqual(coordinator.unreleased_port_count(), 1)
        self.assertIs(coordinator._unreleased_ports[0], other)

    def test_stopped_failed_recovery_notifies_window_but_does_not_apply_result(self):
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        coordinator._instrument_ports.remember_unreleased_port(Mock(), run=coordinator.prepared_run)
        restored = []
        coordinator.add_instrument_recovery_settled_observer(lambda: restored.append(True))
        self.assertTrue(coordinator.start_instrument_recovery())
        worker.error_message = "recovery cancelled"

        self.assertTrue(coordinator.stop_instrument_worker(100))
        self.assertEqual(restored, [True])
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertFalse(coordinator.instrument_recovery_in_progress())

    def test_stop_timeout_does_not_notify_recovery_settled(self):
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        coordinator._instrument_ports.remember_unreleased_port(Mock(), run=coordinator.prepared_run)
        restored = []
        coordinator.add_instrument_recovery_settled_observer(lambda: restored.append(True))
        worker.wait = lambda _timeout: False
        self.assertTrue(coordinator.start_instrument_recovery())

        self.assertFalse(coordinator.stop_instrument_worker(0))
        self.assertEqual(restored, [])
        self.assertTrue(coordinator.instrument_recovery_in_progress())

    def test_duplicate_recovery_request_is_rejected_while_worker_runs(self):
        worker = _RecoveryWorker()
        worker.finish_immediately = False
        coordinator = self._coordinator(worker)
        coordinator._instrument_ports.remember_unreleased_port(Mock(), run=coordinator.prepared_run)

        self.assertTrue(coordinator.start_instrument_recovery())
        self.assertFalse(coordinator.start_instrument_recovery())
        self.assertTrue(coordinator.instrument_recovery_in_progress())


if __name__ == "__main__":
    unittest.main()
