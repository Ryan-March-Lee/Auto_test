"""Explicit runtime test doubles for Qt coordinator/worker construction.

UI tests must not import the application composition root.  These factories only
use presentation contracts and application port shapes; callers inject or patch
the individual methods they exercise.
"""

from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

from presentation.qt.coordinator_factories import CoordinatorFactories
from presentation.qt.measurement_worker_factories import build_measurement_worker_factories
from presentation.qt.workers import InstrumentRecoveryWorker, InstrumentWorker


def _port_double(*methods):
    return SimpleNamespace(**{name: Mock(name=name) for name in methods})


def build_runtime_factories(**overrides):
    """Build isolated ``CoordinatorFactories`` with no real backend adapters."""
    measurements = {
        "create_cable_loss_measurement": Mock(name="create_cable_loss_measurement"),
        "create_driver_mapping_measurement": Mock(name="create_driver_mapping_measurement"),
        "create_amplifier_measurement": Mock(name="create_amplifier_measurement"),
    }
    values = {
        "run_preparation": _port_double("prepare", "load"),
        "simulation_preparation": _port_double("prepare"),
        "simulation_discard": _port_double("discard"),
        "simulation_port": Mock(name="simulation_port"),
        "measurement_workers": Mock(
            side_effect=lambda **kwargs: build_measurement_worker_factories(
                measurement_factories=measurements, **kwargs
            )
        ),
    }
    values.update(overrides)
    return CoordinatorFactories(**values)


def build_instrument_worker_factories(
    *,
    connect_factory=None,
    instrument_worker_type=InstrumentWorker,
    recovery_worker_type=InstrumentRecoveryWorker,
):
    """Return coordinator kwargs; partials allow custom connect-injecting workers."""
    connect_factory = connect_factory or Mock(name="connect_instruments")
    return {
        "instrument_worker_factory": partial(instrument_worker_type, connect_factory=connect_factory),
        "instrument_recovery_worker_factory": partial(
            recovery_worker_type, connect_factory=connect_factory
        ),
    }


def coordinator_factory_kwargs(**overrides):
    """Default required runtime factories, suitable for ``ApplicationCoordinator``."""
    kwargs = {
        "factories": build_runtime_factories(),
        **build_instrument_worker_factories(),
    }
    kwargs.update(overrides)
    return kwargs


__all__ = [
    "build_runtime_factories",
    "build_instrument_worker_factories",
    "coordinator_factory_kwargs",
]
