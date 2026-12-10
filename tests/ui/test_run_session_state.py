"""PG-04 D5：运行会话身份、pending 所有权与最终化标志的状态契约。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.run_session_state import RunSessionState
from tests.support.runtime_factories import coordinator_factory_kwargs


def _run(name):
    return SimpleNamespace(run_id=name)


class RunSessionStateTests(unittest.TestCase):
    def test_pending_reference_and_ownership_are_registered_together(self):
        state = RunSessionState()
        run = _run("new")

        state.register_pending(run, created_here=True)

        self.assertIs(state.pending_run, run)
        self.assertTrue(state.pending_run_created_here)
        with self.assertRaises(RuntimeError):
            state.register_pending(_run("other"), created_here=False)
        self.assertIs(state.pending_run, run)
        self.assertTrue(state.pending_run_created_here)
        with self.assertRaises(ValueError):
            state.register_pending(None, created_here=True)

    def test_commit_publishes_run_and_clears_pending_ownership(self):
        state = RunSessionState()
        run = _run("new")
        state.register_pending(run, created_here=True)

        self.assertIs(state.commit_pending(), run)
        self.assertIs(state.prepared_run, run)
        self.assertIs(state.background_run, run)
        self.assertIsNone(state.pending_run)
        self.assertFalse(state.pending_run_created_here)
        with self.assertRaises(RuntimeError):
            state.commit_pending()

    def test_compensation_of_reused_run_keeps_its_directory_candidate(self):
        state = RunSessionState()
        reused = _run("reused")
        state.prepared_run = reused
        state.background_run = reused
        state.register_pending(reused, created_here=False)

        self.assertTrue(state.clear_pending(expected=reused))

        self.assertIsNone(state.pending_run)
        self.assertFalse(state.pending_run_created_here)
        self.assertIs(state.background_run, reused)

    def test_successful_discard_clears_only_the_matching_background_candidate(self):
        state = RunSessionState()
        pending = _run("discarded")
        state.background_run = pending
        state.register_pending(pending, created_here=True)

        self.assertTrue(state.clear_pending(expected=pending, clear_background=True))

        self.assertIsNone(state.pending_run)
        self.assertFalse(state.pending_run_created_here)
        self.assertIsNone(state.background_run)

    def test_late_compensation_cannot_clear_a_new_pending_identity(self):
        state = RunSessionState()
        old = _run("old")
        new = _run("new")
        state.register_pending(old, created_here=True)
        state.clear_pending(expected=old)
        state.register_pending(new, created_here=True)

        self.assertFalse(state.clear_pending(expected=old, clear_background=True))
        self.assertIs(state.pending_run, new)
        self.assertTrue(state.pending_run_created_here)

    def test_snapshot_restores_pending_and_ownership_as_a_pair(self):
        state = RunSessionState()
        pending = _run("pending")
        prepared = _run("prepared")
        state.prepared_run = prepared
        state.background_run = pending
        state.register_pending(pending, created_here=True)
        state.saved_configuration_pending = True
        state.reconnecting = True
        state.connection_cancelling = True
        snapshot = state.capture_identity()

        state.clear_identity()
        state.restore_identity(snapshot)

        self.assertIs(state.prepared_run, prepared)
        self.assertIs(state.background_run, pending)
        self.assertIs(state.pending_run, pending)
        self.assertTrue(state.pending_run_created_here)
        self.assertTrue(state.saved_configuration_pending)
        self.assertTrue(state.reconnecting)
        self.assertTrue(state.connection_cancelling)

    def test_restoring_empty_pending_cannot_restore_an_owner_bit(self):
        state = RunSessionState()
        state.restore_identity({"pending_run": None, "pending_run_created_here": True})
        self.assertIsNone(state.pending_run)
        self.assertFalse(state.pending_run_created_here)

    def test_clear_identity_resets_all_finalization_flags(self):
        state = RunSessionState()
        state.prepared_run = _run("prepared")
        state.background_run = _run("background")
        state.register_pending(_run("pending"), created_here=True)
        state.saved_configuration_pending = True
        state.reconnecting = True
        state.connection_cancelling = True

        state.clear_identity()

        self.assertIsNone(state.prepared_run)
        self.assertIsNone(state.background_run)
        self.assertIsNone(state.pending_run)
        self.assertFalse(state.pending_run_created_here)
        self.assertFalse(state.saved_configuration_pending)
        self.assertFalse(state.reconnecting)
        self.assertFalse(state.connection_cancelling)


class RunSessionCoordinatorCompatibilityTests(unittest.TestCase):
    def _coordinator(self):
        return ApplicationCoordinator(
            log=lambda message: None,
            warn=lambda title, message: None,
            error=lambda message: None,
            gui_data_service=MagicMock(),
            config_path=Path("config.json"),
            **coordinator_factory_kwargs(),
        )

    def test_coordinator_properties_forward_to_the_single_state_object(self):
        coordinator = self._coordinator()
        run = _run("run")

        coordinator.prepared_run = run
        coordinator.background_run = run
        coordinator._stage_pending_run(run, created_here=True)
        coordinator._saved_configuration_pending = True
        coordinator._reconnecting = True
        coordinator.connection_cancelling = True

        self.assertIs(coordinator._run_session.prepared_run, run)
        self.assertIs(coordinator._run_session.background_run, run)
        self.assertIs(coordinator._run_session.pending_run, run)
        self.assertTrue(coordinator._run_session.pending_run_created_here)
        self.assertTrue(coordinator._run_session.saved_configuration_pending)
        self.assertTrue(coordinator._run_session.reconnecting)
        self.assertTrue(coordinator._run_session.connection_cancelling)

    def test_reused_context_compensation_keeps_background_run(self):
        coordinator = self._coordinator()
        reused = _run("reused")
        repository = MagicMock()
        reused.run_repository = repository
        coordinator.prepared_run = reused
        coordinator.background_run = reused
        coordinator._stage_pending_run(reused, created_here=False)
        coordinator._set_state(RunFlowState.FINALIZING)

        self.assertTrue(coordinator._compensate_pending_run())

        self.assertIsNone(coordinator._pending_run)
        self.assertFalse(coordinator._pending_run_created_here)
        self.assertIs(coordinator.background_run, reused)
        repository.discard_run.assert_not_called()

    def test_failed_discard_retains_pending_and_ownership_for_retry(self):
        coordinator = self._coordinator()
        pending = _run("pending")
        coordinator.background_run = pending
        coordinator._stage_pending_run(pending, created_here=True)
        coordinator._discard_pending_run = MagicMock(side_effect=OSError("目录占用"))

        self.assertFalse(coordinator._compensate_pending_run())

        self.assertIs(coordinator._pending_run, pending)
        self.assertTrue(coordinator._pending_run_created_here)
        self.assertIs(coordinator.background_run, pending)


if __name__ == "__main__":
    unittest.main()
