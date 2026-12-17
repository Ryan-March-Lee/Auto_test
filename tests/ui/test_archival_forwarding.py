"""Worker and controller archival-outcome forwarding behavior."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from application.dto.archival import (
    ArchivalOutcome,
    ArchivalTestStatus,
    ArchivedArtifact,
)
from domain.run.models import ArtifactKind
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind

from tests.contract_doubles import contract_run


RUN_ID = "20260101T000000Z_deadbeef"
CSV_PATH = "artifacts/amplifier.csv"
REPORT_PATH = "artifacts/amplifier_report.html"
_PREPARED_RUN = contract_run(RUN_ID)


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in tuple(self.slots):
            slot(*args)


class Signals:
    def __init__(self):
        for name in (
            "progress", "message", "data_update", "result", "archival", "finished",
            "stopped", "error", "step_pause", "rejected", "state_changed",
        ):
            setattr(self, name, Signal())


def _run(run_id=RUN_ID):
    return type("PreparedRun", (), {
        "run_id": run_id, "run_repository": object(),
        "run_directory": f"runs/{run_id}",
        "hardware_connection_path": lambda self: None,
    })()


def _amplifier_outcome(
    *,
    csv: ArchivedArtifact | None = None,
    test_status: ArchivalTestStatus = ArchivalTestStatus.COMPLETED,
) -> ArchivalOutcome:
    return ArchivalOutcome(
        run_id=RUN_ID,
        stage="amplifier",
        test_status=test_status,
        formal_result_path="results/amplifier_measurement.json",
        artifacts=(
            csv or ArchivedArtifact.completed(ArtifactKind.CSV, CSV_PATH),
            ArchivedArtifact.completed(ArtifactKind.REPORT, REPORT_PATH),
        ),
        archived_at="2026-01-01T00:00:00+00:00",
    )


def _partial_outcome(stage: str, result_path: str) -> ArchivalOutcome:
    return ArchivalOutcome(
        run_id=RUN_ID,
        stage=stage,
        test_status=ArchivalTestStatus.PARTIAL,
        formal_result_path=result_path,
        artifacts=(
            ArchivedArtifact.not_applicable(ArtifactKind.CSV),
            ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
        ),
    )


class WorkerArchivalForwardingTests(unittest.TestCase):
    """worker 把应用用例的归档结果原样转发，没有结果时不发事件。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtCore import QCoreApplication

        cls.app = QCoreApplication.instance() or QCoreApplication([])

    class _Service:
        def __init__(self, outcome):
            self.last_result = {"results": {}}
            self.last_archival_outcome = outcome

        def measure_all_frequencies(self):
            return None

    def _run_worker(self, worker_type, factory_name, outcome):
        service = self._Service(outcome)
        worker = worker_type(
            sleep_fn=lambda _seconds: None,
            prepared_run=_run(),
            measurement_factory=lambda *_args, **_kwargs: service,
        )
        received = []
        worker.signals.archival.connect(received.append)
        worker.run()
        return received

    def test_worker_publishes_the_archival_outcome(self):
        from presentation.qt.workers import AmplifierWorker

        outcome = _amplifier_outcome()
        received = self._run_worker(
            AmplifierWorker, "create_amplifier_measurement", outcome
        )

        self.assertEqual(received, [outcome])

    def test_worker_without_archival_outcome_stays_silent(self):
        from presentation.qt.workers import AmplifierWorker

        received = self._run_worker(
            AmplifierWorker, "create_amplifier_measurement", None
        )

        self.assertEqual(received, [])


class ControllerArchivalForwardingTests(unittest.TestCase):
    """controller 只转发与当前测量类型对应的归档阶段。"""

    class _Worker:
        def __init__(self):
            self.signals = Signals()
            self.started = False

        def start(self):
            self.started = True

        def stop(self):
            return None

        def cancel(self):
            return None

    def setUp(self):
        self.workers = []

        def factory(_command, *, measurement_port=None):
            worker = self._Worker()
            self.workers.append(worker)
            return worker

        self.controller = MeasurementController(
            {kind: factory for kind in MeasurementKind}, lambda: "config.json"
        )
        self.received = []
        self.controller.signals.archival.connect(self.received.append)

    def test_matching_stage_is_forwarded_and_other_stages_are_dropped(self):
        self.assertTrue(
            self.controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN))
        )
        amplifier_outcome = _amplifier_outcome()
        self.workers[-1].signals.archival.emit(amplifier_outcome)

        self.assertEqual(self.received, [amplifier_outcome])

        self.workers[-1].signals.archival.emit(
            _partial_outcome("cable_loss", "inputs/cable_loss.json")
        )
        self.assertEqual(len(self.received), 1)


if __name__ == "__main__":
    unittest.main()
