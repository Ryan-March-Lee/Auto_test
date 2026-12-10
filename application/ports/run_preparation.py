"""Narrow run-preparation port consumed by the presentation layer."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from application.dto.prepared_run import PreparedRun


@runtime_checkable
class RunPreparationPort(Protocol):
    """Create or reopen frozen runs without exposing composition dependencies.

    The adapter owns path services, repositories and configuration I/O. Callers only
    provide the configuration source, the hardware snapshot to freeze and the run
    identity; the returned DTO is the sole input to later hardware/measurement assembly.
    """

    def prepare(
        self,
        config_path: str,
        *,
        hardware_config: Mapping[str, Any],
        run_id: str | None = None,
    ) -> PreparedRun: ...

    def load(
        self,
        run_id: str,
        *,
        config_path: Path | None = None,
    ) -> PreparedRun: ...
