"""Narrow simulated-run lifecycle ports consumed by presentation.

Adapters own configuration/readings I/O, run creation and compensation. These
protocols deliberately expose no concrete repository, path service or instrument
port implementation; the app composition root injects adapters into the coordinator.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from application.dto.measurement_results import MeasurementType
from application.dto.simulated_run import (
    SimulatedRunAssembly,
    SimulationDiscardOutcome,
)
from application.dto.simulation_readings import SimulationReadings


@runtime_checkable
class SimulationPreparationPort(Protocol):
    """Create a frozen simulated run and its scoped result query.

    The adapter owns the time scale; presentation does not pass a second,
    potentially different value for the run marker and worker waits.
    """

    def prepare(
        self,
        candidate: Mapping[str, Any],
        match: Any,
        *,
        mock_paths: Any,
        paths: Any,
        now: datetime | None = None,
    ) -> SimulatedRunAssembly: ...


@runtime_checkable
class SimulationDiscardPort(Protocol):
    """Compensate an uncommitted simulated run with a structured outcome."""

    def discard(
        self, assembly: SimulatedRunAssembly
    ) -> SimulationDiscardOutcome: ...


@runtime_checkable
class SimulationPortFactory(Protocol):
    """Build a run-level measurement port from already frozen readings."""

    def __call__(
        self, readings: Mapping[MeasurementType, SimulationReadings]
    ) -> Any: ...


__all__ = [
    "SimulationDiscardPort",
    "SimulationPortFactory",
    "SimulationPreparationPort",
]
