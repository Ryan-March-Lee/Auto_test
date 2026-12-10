"""Narrow application port for adopting an explicitly selected stage result."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from application.dto.measurement_requests import StageResultDigest


@runtime_checkable
class ExternalStageResultAdoptionPort(Protocol):
    """Validate and register an external result in the current frozen run.

    Path services and repository construction belong to the composition root. The
    caller supplies only the current run, explicit path, selection digest and consumer.
    """

    def adopt(
        self,
        prepared_run: Any,
        stage: str,
        path: Path | str,
        *,
        digest: StageResultDigest | None,
        consumer: str,
    ) -> bool: ...
