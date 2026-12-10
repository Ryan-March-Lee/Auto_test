"""PG-04 C3/D10：测量门面只通过注入端口采用外部阶段结果。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from application.ports.stage_result_adoption import ExternalStageResultAdoptionPort
from domain.run.models import RunStatus, default_manifest
from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.measurement_session import MeasurementSession
from presentation.qt.run_session_state import RunSessionState
from presentation.qt.simulation_session import SimulationSession


def _coordinator(*, status=RunStatus.CREATED, prepared=True):
    coordinator = ApplicationCoordinator.__new__(ApplicationCoordinator)
    coordinator._run_session = RunSessionState()
    repository = Mock()
    repository.load_manifest.return_value = default_manifest("run-1", status=status)
    coordinator.prepared_run = (
        SimpleNamespace(run_id="run-1", run_repository=repository) if prepared else None
    )
    coordinator.paths = Mock()
    coordinator._simulation = SimulationSession(
        host=coordinator,
        session=coordinator._run_session,
        ports=Mock(current_port=None),
        configuration=Mock(),
        preparation=Mock(),
        discard=Mock(),
        port_factory=Mock(),
        mock_paths=None,
    )
    factory = Mock(return_value=Mock(spec=ExternalStageResultAdoptionPort))
    factory.return_value.adopt.return_value = True
    coordinator._measurement_session = MeasurementSession(
        host=coordinator,
        simulation=coordinator._simulation,
        controller=None,
        config_path_provider=lambda: Path("hardware_config.json"),
        stage_result_adoption_factory=factory,
    )
    return coordinator


class ExternalStageResultAdoptionCoordinatorTests(unittest.TestCase):
    def test_forwards_explicit_selection_to_injected_port(self):
        coordinator = _coordinator()
        self.assertTrue(
            coordinator.adopt_external_stage_result(
                "cable_loss",
                "test_results/cable_loss/20260101T000000Z_abcd.json",
                digest="digest",
                consumer="amplifier",
            )
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_called_once_with(coordinator.paths)
        coordinator._measurement_session._stage_result_adoption_factory.return_value.adopt.assert_called_once_with(
            coordinator.prepared_run,
            "cable_loss",
            "test_results/cable_loss/20260101T000000Z_abcd.json",
            digest="digest",
            consumer="amplifier",
        )

    def test_factory_uses_current_simulated_result_scope(self):
        coordinator = _coordinator()
        simulated_paths = Mock()
        coordinator._simulated_run = SimpleNamespace(paths=simulated_paths)
        coordinator.adopt_external_stage_result(
            "cable_loss", "selected.json", digest=None, consumer="cable_loss"
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_called_once_with(simulated_paths)

    def test_no_bound_run_only_previews(self):
        coordinator = _coordinator(prepared=False)
        self.assertIsNone(
            coordinator.adopt_external_stage_result(
                "cable_loss", Path("selected.json"), digest=None, consumer="amplifier"
            )
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_not_called()
        coordinator._measurement_session._stage_result_adoption_factory.return_value.adopt.assert_not_called()

    def test_terminal_run_only_previews(self):
        coordinator = _coordinator(status=RunStatus.COMPLETED)
        self.assertIsNone(
            coordinator.adopt_external_stage_result(
                "cable_loss", "selected.json", digest=None, consumer="amplifier"
            )
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_not_called()
        coordinator._measurement_session._stage_result_adoption_factory.return_value.adopt.assert_not_called()

    def test_missing_injection_never_falls_back_to_app(self):
        coordinator = _coordinator()
        coordinator._measurement_session._stage_result_adoption_factory = None
        with self.assertRaisesRegex(RuntimeError, "未注入外部阶段结果采用端口"):
            coordinator.adopt_external_stage_result(
                "cable_loss", "selected.json", digest=None, consumer="amplifier"
            )


if __name__ == "__main__":
    unittest.main()
