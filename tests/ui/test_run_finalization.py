"""D8：正式运行最终化事务的提交、补偿与重连契约。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from presentation.qt.instrument_port_lifecycle import InstrumentPortManager
from presentation.qt.instrument_worker_manager import InstrumentWorkerManager
from presentation.qt.run_finalization import RunFinalizationTransaction
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.run_session_state import RunSessionState


class _Port:
    def __init__(self) -> None:
        self.close_calls = 0

    def close_all(self, *, close_rf: bool = False) -> list[object]:
        self.close_calls += 1
        return []


class RunFinalizationTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.session = RunSessionState()
        self.ports = InstrumentPortManager(log=MagicMock())
        self.workers = InstrumentWorkerManager(
            connection_worker_factory=MagicMock(),
            recovery_worker_factory=MagicMock(),
            log=MagicMock(),
            warn=MagicMock(),
            adopt_unreleased_port=self.ports.remember_unreleased_port,
            close_handoff_port=self.ports.close_port,
            on_connection_unreported=MagicMock(),
            on_recovery_finished=MagicMock(),
        )
        self.configuration = MagicMock()
        self.configuration.test_config_page = object()
        self.configuration.power_page = None
        self.configuration.configuration_editor = None
        self.configuration.config = {"test_plan": {}}
        self.configuration.validate_configuration.return_value = True
        self.configuration.save_configuration.return_value = True
        self.run_preparation = MagicMock()
        self.host = SimpleNamespace(
            _state=RunFlowState.CONFIGURING,
            _log=MagicMock(),
            _warn=MagicMock(),
            _simulated_run=None,
            _mock_snapshot_name=None,
            config_path="config.json",
            _set_state=self._set_state,
            _refuse_while_measuring=MagicMock(return_value=False),
            _measurement_is_active=MagicMock(return_value=False),
            instrument_worker_running=self.workers.running,
            has_instrument_worker=self.workers.has_worker,
            instrument_worker_owns_port=self.workers.has_unadopted_ports,
            release_instrument_port=MagicMock(return_value=True),
            release_instrument_for_new_run=MagicMock(return_value=True),
            has_unreleased_ports=self.ports.has_unreleased_ports,
            _forget_session_run_identity=MagicMock(),
            _sync_page_read_only=MagicMock(return_value=None),
            _start_connection_worker=MagicMock(return_value=True),
            _reusable_run_context=MagicMock(return_value=None),
            accept_instrument_controller=self._accept_port,
            _adopt_worker_unreleased_port=MagicMock(return_value=False),
            run_status_text=MagicMock(return_value="status"),
            run_status_changed=MagicMock(),
        )
        self.transaction = RunFinalizationTransaction(
            host=self.host,
            session=self.session,
            ports=self.ports,
            workers=self.workers,
            configuration=self.configuration,
            run_preparation=self.run_preparation,
        )
        self.transaction._discard_pending_run = MagicMock()

    def _set_state(self, state: RunFlowState) -> None:
        self.host._state = state

    def _accept_port(self, port: object, *, run: object = None) -> bool:
        # 端口交接时运行身份尚未发布；提交完成后两者才同时可见。
        self.assertIs(self.session.prepared_run, self.old_run)
        return self.ports.install_port(port, run=run)

    def test_configuration_and_run_preparation_are_required(self) -> None:
        with self.assertRaises(TypeError):
            RunFinalizationTransaction(
                host=self.host, session=self.session, ports=self.ports,
                workers=self.workers, configuration=None,
                run_preparation=self.run_preparation,
            )
        with self.assertRaises(TypeError):
            RunFinalizationTransaction(
                host=self.host, session=self.session, ports=self.ports,
                workers=self.workers, configuration=self.configuration,
                run_preparation=object(),
            )

    def test_commit_publishes_pending_identity_only_after_port_handoff(self) -> None:
        self.old_run = object()
        pending = object()
        self.session.prepared_run = self.old_run
        self.session.register_pending(pending, created_here=True)
        self.host._state = RunFlowState.FINALIZING
        port = _Port()

        self.assertTrue(self.transaction.commit_finalization(port))

        self.assertIs(self.session.prepared_run, pending)
        self.assertIs(self.session.background_run, pending)
        self.assertIsNone(self.session.pending_run)
        self.assertIs(self.ports.current_port, port)
        self.assertIs(self.host._state, RunFlowState.CONNECTED)

    def test_compensation_failure_keeps_pending_identity_and_blocks_session(self) -> None:
        pending = SimpleNamespace(run_id="pending", run_repository=object())
        self.session.register_pending(pending, created_here=True)
        self.host._state = RunFlowState.FINALIZING
        self.transaction._discard_pending_run.side_effect = OSError("directory busy")

        self.assertFalse(self.transaction._abort_finalization("connection failed"))

        self.assertIs(self.session.pending_run, pending)
        self.assertTrue(self.session.pending_run_created_here)
        self.assertIs(self.host._state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.transaction._discard_pending_run.assert_called_once_with(pending)

    def test_reused_run_compensation_clears_only_references(self) -> None:
        pending = SimpleNamespace(run_id="reused", run_repository=object())
        self.session.register_pending(pending, created_here=False)
        self.host._state = RunFlowState.FINALIZING

        self.assertTrue(self.transaction._abort_finalization("connection failed"))

        self.assertIsNone(self.session.pending_run)
        self.transaction._discard_pending_run.assert_not_called()
        self.assertIs(self.host._state, RunFlowState.CONFIGURING)

    def test_reconnect_does_not_save_or_prepare_another_run(self) -> None:
        run = object()
        self.session.prepared_run = run
        self.host._state = RunFlowState.RECONNECT_REQUIRED

        self.assertTrue(self.transaction.finalize_configuration())

        self.configuration.save_configuration.assert_not_called()
        self.run_preparation.prepare.assert_not_called()
        self.host._start_connection_worker.assert_called_once_with(run, None)
        self.assertTrue(self.session.reconnecting)
        self.assertIs(self.session.prepared_run, run)

    def test_compensation_waits_until_worker_resources_are_adopted(self) -> None:
        pending = SimpleNamespace(run_id="pending", run_repository=object())
        self.session.register_pending(pending, created_here=True)
        self.host._state = RunFlowState.FINALIZING
        worker = SimpleNamespace(isRunning=lambda: False, _handoff_port=object())
        self.workers.connection_worker = worker

        self.assertFalse(self.transaction._abort_finalization("connection failed"))
        self.assertIs(self.session.pending_run, pending)
        self.transaction._discard_pending_run.assert_not_called()
        self.workers.connection_worker = None
        self.assertTrue(self.transaction._abort_finalization("connection failed"))
        self.transaction._discard_pending_run.assert_called_once_with(pending)

    def test_stopped_connection_result_cannot_commit_after_wait_timeout(self) -> None:
        pending = SimpleNamespace(run_id="pending", run_repository=object())
        self.session.register_pending(pending, created_here=True)
        self.host._state = RunFlowState.FINALIZING
        worker = MagicMock()
        worker.isRunning.return_value = True
        worker.wait.return_value = False
        worker._handoff_port = object()
        self.workers.connection_worker = worker
        self.assertFalse(self.workers.stop(0))
        port = _Port()

        self.assertFalse(self.transaction.commit_finalization(port))
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(self.session.prepared_run)
        self.assertIs(self.host._state, RunFlowState.FINALIZING)

    def test_cancelled_connection_closes_port_and_uses_same_compensation(self) -> None:
        pending = SimpleNamespace(run_id="pending", run_repository=object())
        self.session.register_pending(pending, created_here=True)
        self.session.connection_cancelling = True
        self.host._state = RunFlowState.FINALIZING
        port = _Port()

        self.assertFalse(self.transaction.commit_finalization(port))

        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(self.session.pending_run)
        self.assertFalse(self.session.connection_cancelling)
        self.transaction._discard_pending_run.assert_called_once_with(pending)


if __name__ == "__main__":
    unittest.main()
