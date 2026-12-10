"""Real Qt application factories for integration tests."""

from app.qt_composition import build_coordinator_factory_kwargs


def coordinator_factory_kwargs(
    paths=None,
    *,
    instrument_worker_factory=None,
    instrument_recovery_worker_factory=None,
):
    return build_coordinator_factory_kwargs(
        paths,
        instrument_worker_type=instrument_worker_factory,
        instrument_recovery_worker_type=instrument_recovery_worker_factory,
    )
