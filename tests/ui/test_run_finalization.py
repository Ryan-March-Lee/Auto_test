"""D8：正式运行最终化事务的提交、补偿与重连契约。"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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
            is_mock_mode=MagicMock(return_value=False),
            _measurement_is_active=MagicMock(return_value=False),
            instrument_worker_running=self.workers.running,
            has_instrument_worker=self.workers.has_worker,
            instrument_worker_owns_port=self.workers.has_unadopted_ports,
            release_instrument_port=MagicMock(return_value=True),
            release_instrument_for_new_run=MagicMock(return_value=True),
            has_unreleased_ports=self.ports.has_unreleased_ports,
            _forget_session_run_identity=MagicMock(),
            _sync_page_read_only=MagicMock(return_value=None),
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

    def test_configuration_persistence_marks_only_changed_run_context_invalid(self) -> None:
        run = SimpleNamespace(hardware_config={"source": "frozen"})
        self.session.prepared_run = run
        with patch(
            "presentation.qt.run_finalization._configurations_equivalent",
            return_value=False,
        ):
            self.transaction.on_configuration_persisted()
        self.assertTrue(self.session.saved_configuration_pending)

        with patch(
            "presentation.qt.run_finalization._configurations_equivalent",
            return_value=True,
        ):
            self.transaction.on_configuration_persisted()
        self.assertFalse(self.session.saved_configuration_pending)

        self.session.prepared_run = None
        self.transaction.on_configuration_persisted()
        self.assertFalse(self.session.saved_configuration_pending)

    def test_load_prepared_run_commits_identity_only_after_backfill_and_release(self) -> None:
        old_run = object()
        prepared = SimpleNamespace(run_id="loaded", run_directory=Path("runs/loaded"))
        self.session.prepared_run = old_run
        self.session.saved_configuration_pending = True
        self.run_preparation.load.return_value = prepared
        observed = []

        def release():
            observed.append((self.session.prepared_run, self.session.background_run))
            return True

        self.host.release_instrument_for_new_run.side_effect = release

        self.assertIs(self.transaction.load_prepared_run("loaded"), prepared)

        self.assertEqual(observed, [(old_run, None)])
        self.run_preparation.load.assert_called_once_with(
            "loaded", config_path=Path("config.json")
        )
        self.configuration.apply_run_configuration.assert_called_once_with(prepared)
        self.assertIs(self.session.prepared_run, prepared)
        self.assertIs(self.session.background_run, prepared)
        self.assertFalse(self.session.saved_configuration_pending)
        self.assertIs(self.host._state, RunFlowState.RECONNECT_REQUIRED)

    def test_load_release_failure_restores_the_editing_state(self) -> None:
        old_run = object()
        prepared = SimpleNamespace(run_id="loaded", run_directory=Path("runs/loaded"))
        snapshot = {"config": {"old": True}, "page_configs": ()}
        self.session.prepared_run = old_run
        self.run_preparation.load.return_value = prepared
        self.configuration.capture_editing_state.return_value = snapshot
        self.host.release_instrument_for_new_run.return_value = False

        self.assertIsNone(self.transaction.load_prepared_run("loaded"))

        self.configuration.restore_editing_state.assert_called_once_with(snapshot)
        self.assertIs(self.session.prepared_run, old_run)
        self.assertIs(self.host._state, RunFlowState.CONFIGURING)

    def test_load_backfill_failure_keeps_identity_and_does_not_release_port(self) -> None:
        old_run = object()
        prepared = SimpleNamespace(run_id="loaded", run_directory=Path("runs/loaded"))
        self.session.prepared_run = old_run
        self.run_preparation.load.return_value = prepared
        self.configuration.apply_run_configuration.return_value = False

        self.assertIsNone(self.transaction.load_prepared_run("loaded"))

        self.assertIs(self.session.prepared_run, old_run)
        self.host.release_instrument_for_new_run.assert_not_called()
        self.assertIs(self.host._state, RunFlowState.CONFIGURING)

    def test_reusable_context_skips_an_unusable_background_snapshot(self) -> None:
        background = SimpleNamespace(
            run_id="background",
            hardware_config={"source": "background"},
            hardware_connection_path=MagicMock(side_effect=OSError("missing")),
        )
        prepared = SimpleNamespace(
            run_id="prepared",
            hardware_config={"source": "prepared"},
            hardware_connection_path=MagicMock(return_value=Path("frozen.json")),
        )
        self.session.background_run = background
        self.session.prepared_run = prepared

        with patch("presentation.qt.run_finalization._configurations_equivalent", return_value=True):
            self.assertIs(self.transaction._reusable_run_context(), prepared)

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

    def test_commit_keeps_the_session_when_the_state_page_raises(self) -> None:
        self.old_run = object()
        pending = object()
        self.session.prepared_run = self.old_run
        self.session.register_pending(pending, created_here=True)
        self.host._state = RunFlowState.FINALIZING

        def raise_after_assignment(state: RunFlowState) -> None:
            self.host._state = state
            raise RuntimeError("状态栏不可用")

        self.host._set_state = raise_after_assignment
        port = _Port()

        self.assertTrue(self.transaction.commit_finalization(port))

        self.assertIs(self.session.prepared_run, pending)
        self.assertIs(self.host._state, RunFlowState.CONNECTED)
        self.assertIs(self.ports.current_port, port)

    def test_abort_waits_while_the_connection_worker_still_runs(self) -> None:
        pending = SimpleNamespace(run_id="pending", run_repository=object())
        self.session.register_pending(pending, created_here=True)
        self.host._state = RunFlowState.FINALIZING
        worker = SimpleNamespace(
            isRunning=lambda: True, _handoff_port=None, unreleased_port=None
        )
        self.workers.connection_worker = worker

        self.assertFalse(self.transaction.fail_finalization("connection failed"))

        self.assertIs(self.session.pending_run, pending)
        self.transaction._discard_pending_run.assert_not_called()
        self.assertIs(self.host._state, RunFlowState.FINALIZING)

        self.workers.connection_worker = None
        self.assertTrue(self.transaction.fail_finalization("connection failed"))
        self.transaction._discard_pending_run.assert_called_once_with(pending)
        self.assertIsNone(self.session.pending_run)
        self.assertIs(self.host._state, RunFlowState.CONFIGURING)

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

        with patch.object(self.transaction, "_start_connection_worker", return_value=True) as start:
            self.assertTrue(self.transaction.finalize_configuration())

        self.configuration.save_configuration.assert_not_called()
        self.run_preparation.prepare.assert_not_called()
        start.assert_called_once_with(run, None)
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
