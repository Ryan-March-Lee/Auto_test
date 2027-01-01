"""Explicit application factories consumed by the Qt coordinator.

The application composition root constructs this value. Presentation never imports
app or discovers a default implementation when a factory is missing. Raw connection
and measurement adapters stay in app; only their bound entry points cross here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from application.ports.run_preparation import RunPreparationPort
from application.ports.simulation import (
    SimulationDiscardPort,
    SimulationPortFactory,
    SimulationPreparationPort,
)

from .measurement_controller_contract import WorkerFactories


@dataclass(frozen=True)
class CoordinatorFactories:
    """Bound application adapters required by one coordinator instance."""

    run_preparation: RunPreparationPort
    simulation_preparation: SimulationPreparationPort
    simulation_discard: SimulationDiscardPort
    simulation_port: SimulationPortFactory
    measurement_workers: Callable[..., WorkerFactories]
    resume_workers: Callable[..., Any] | None = None

    def __post_init__(self) -> None:
        for name, methods in (
            ("run_preparation", ("prepare", "load")),
            ("simulation_preparation", ("prepare",)),
            ("simulation_discard", ("discard",)),
            ("simulation_port", ()),
            ("measurement_workers", ()),
        ):
            value = getattr(self, name)
            valid = callable(value) if not methods else all(
                callable(getattr(value, method, None)) for method in methods
            )
            if not valid:
                raise TypeError(f"必须显式注入 {name} 工厂")
        if self.resume_workers is not None and not callable(self.resume_workers):
            raise TypeError("resume_workers 必须是可调用对象或 None")


__all__ = ["CoordinatorFactories"]
