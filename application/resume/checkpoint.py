"""Shared per-point checkpoint commit adapter for measurement loops (S2.1).

Boundaries and invariants:

- Depends only on application ports/DTOs and domain resume types; never imports
  instrument ports, concrete safety cleanup, SQLite, or infrastructure modules.
- The caller owns the authorized measurement session lease. This adapter never
  acquires or releases ``ResumeSessionLease``, never reconciles unclosed attempts,
  never deletes rows/tasks, and never infers abnormal process exit.
- Only measured, valid, complete, non-cancelled points are passed to
  ``ResumeStorePort.commit_point`` so the point, progress, completion markers and
  scan round commit in one store transaction. Same-round retries deduplicate via
  ``LogicalPointIdentity`` and the store unique key; rescans must pass a new
  ``scan_round`` on both ``point.point`` and ``scan_round``.
- Progress and markers are never counted or synthesized from adapter memory:
  ``progress`` and ``last_committed`` only cache facts returned in
  ``PointCommitResult.progress`` / ``PointCommitResult.last_committed`` (optionally
  seeded once from ``read_progress``). Success realtime/progress events are
  published only after ``commit_point`` returns an accepted, non-duplicate result.
- Storage commit exceptions preserve the pre-commit last position, emit an error
  alarm, notify ``on_storage_failure`` and ``request_safety_shutdown`` callbacks
  outside the adapter lock, and re-raise the original exception. Callback or event
  sink errors never replace the storage exception. Adapter locks are never part of
  safety cleanup.
"""

from __future__ import annotations

# Storage ports may surface driver-level exceptions that application code must not
# import (e.g. sqlite3). Catch ordinary Exception (not BaseException) only around the
# store call and callback boundaries via builtins.Exception, matching the existing
# resume management boundary idiom without changing BROAD_CATCH_BASELINE.
import builtins
import inspect
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Callable, Protocol, runtime_checkable

from application.dto.measurement_events import MessageEvent, ProgressEvent, RealtimeDataEvent
from application.dto.resume import PointCommitResult
from application.ports.cancellation import MeasurementCancelled
from application.ports.measurement_events import EventSink
from application.ports.resume_store import ResumeStorePort
from domain.resume.models import (
    CommittedPoint,
    CompletionMarkers,
    LogicalPointIdentity,
    ProgressSnapshot,
    RecoveryPosition,
    ScanRound,
    parse_stage_task_id,
)


__all__ = [
    "CheckpointStorageFailure",
    "PointCheckpointAdapter",
    "PointCheckpointPort",
    "PointCommitAdapter",
]


@runtime_checkable
class PointCheckpointPort(Protocol):
    """Structural protocol accepted by ``_Service`` for optional checkpoint injection."""

    def commit_point(
        self,
        *args: Any,
        point: CommittedPoint | None = None,
        stage_task_id: str | None = None,
        markers: CompletionMarkers,
        scan_round: ScanRound,
        cancelled: bool = False,
        realtime_data: Mapping[str, Any] | None = None,
        progress_stage: str | None = None,
        measurement: str | None = None,
        publish_realtime: bool = True,
        publish_progress: bool = True,
    ) -> PointCommitResult | None:
        """Commit one point through ``ResumeStorePort`` or return None when skipped."""


@dataclass(frozen=True)
class CheckpointStorageFailure:
    """First-class storage failure facts reported to callbacks and inspectors.

    ``last_committed`` and ``progress`` are the last known committed facts from
    before the failed commit attempt, never from the rolled-back point.
    ``callback_errors`` records secondary errors raised by failure/shutdown
    callbacks or the alarm sink; the primary storage ``error`` is never replaced.
    """

    stage_task_id: str
    error: BaseException
    last_committed: RecoveryPosition | None
    progress: ProgressSnapshot | None
    point: LogicalPointIdentity | None = None
    callback_errors: tuple[BaseException, ...] = ()

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        if not isinstance(self.error, BaseException):
            raise TypeError("error must be an exception instance")
        if self.last_committed is not None and not isinstance(
            self.last_committed, RecoveryPosition
        ):
            raise TypeError("last_committed must be a RecoveryPosition or None")
        if self.progress is not None and not isinstance(self.progress, ProgressSnapshot):
            raise TypeError("progress must be a ProgressSnapshot or None")
        if self.point is not None and not isinstance(self.point, LogicalPointIdentity):
            raise TypeError("point must be a LogicalPointIdentity or None")


def _require_event_sink(sink: EventSink | None) -> EventSink | None:
    if sink is None:
        return None
    if not callable(getattr(sink, "publish", None)):
        raise TypeError("event_sink must provide publish(event)")
    return sink


def _require_callback(value: Any, label: str) -> Callable[..., Any] | None:
    if value is None:
        return None
    if not callable(value):
        raise TypeError(f"{label} must be callable or None")
    return value


def _publish(sink: EventSink | None, event: Any) -> None:
    if sink is not None:
        sink.publish(event)


def _invoke_storage_callback(
    callback: Callable[..., Any], failure: CheckpointStorageFailure, *, shutdown: bool
) -> None:
    """Invoke an injected callback using its supported signature shape.

    ``request_safety_shutdown`` prefers zero arguments. ``on_storage_failure``
    prefers ``(failure)`` (and ``(failure.error)`` when its single parameter is named
    like ``error``/``exc``/``exception``/``err``), then ``(error, last_committed)``,
    then ``()``.
    """
    signature = None
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError) as signature_error:
        # Builtins without inspectable signatures fall back to context-only call.
        signature = None
        _ = signature_error

    if shutdown:
        candidates: list[tuple[Any, ...]] = [(), (failure,)]
    else:
        candidates = [
            (failure,),
            (failure.error, failure.last_committed),
            (),
        ]
        if signature is not None:
            params = [
                param
                for param in signature.parameters.values()
                if param.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            has_var_positional = any(
                param.kind is inspect.Parameter.VAR_POSITIONAL
                for param in signature.parameters.values()
            )
            required = [
                param
                for param in params
                if param.default is inspect.Parameter.empty
            ]
            if not has_var_positional and len(params) == 1 and len(required) == 1:
                if params[0].name in {"error", "exc", "exception", "err"}:
                    candidates.insert(0, (failure.error,))

    if signature is not None:
        for args in candidates:
            try:
                signature.bind(*args)
            except TypeError:
                continue
            callback(*args)
            return
    callback(failure)


class PointCommitAdapter:
    """Shared per-point transactional commit adapter over ``ResumeStorePort``.

    ``stage_task_id`` may be fixed at construction or supplied per call. Supported
    ``commit_point`` call forms are ``commit_point(point, ...)``,
    ``commit_point(stage_task_id, point, ...)``, or keyword ``point=`` /
    ``stage_task_id=``. ``cancelled=True`` or a cancelled ``cancellation_token``
    skips the store write and returns None (never a storage failure).
    """

    def __init__(
        self,
        store: ResumeStorePort,
        *,
        event_sink: EventSink | None = None,
        on_storage_failure: Callable[..., Any] | None = None,
        request_safety_shutdown: Callable[..., Any] | None = None,
        cancellation_token: Any | None = None,
        stage_task_id: str | None = None,
        initial_progress: ProgressSnapshot | None = None,
        progress_stage: str | None = None,
        realtime_measurement: str | None = None,
    ) -> None:
        if not callable(getattr(store, "commit_point", None)):
            raise TypeError("store must provide commit_point(...)")
        self._store = store
        self._event_sink = _require_event_sink(event_sink)
        self._on_storage_failure = _require_callback(
            on_storage_failure, "on_storage_failure"
        )
        self._request_safety_shutdown = _require_callback(
            request_safety_shutdown, "request_safety_shutdown"
        )
        self._cancellation_token = cancellation_token
        self._stage_task_id = stage_task_id
        if stage_task_id is not None:
            parse_stage_task_id(stage_task_id)
        if initial_progress is not None:
            if not isinstance(initial_progress, ProgressSnapshot):
                raise TypeError("initial_progress must be a ProgressSnapshot or None")
            if stage_task_id is not None and initial_progress.stage_task_id != stage_task_id:
                raise ValueError("initial_progress does not belong to stage_task_id")
        self._progress_stage = progress_stage
        self._realtime_measurement = realtime_measurement
        self._lock = threading.Lock()
        self._progress = initial_progress
        self._last_committed = (
            initial_progress.last_committed if initial_progress is not None else None
        )
        self._initial_progress_tasks: set[str] = (
            {initial_progress.stage_task_id} if initial_progress is not None else set()
        )
        self._last_storage_failure: CheckpointStorageFailure | None = None
        self._last_storage_failure_alarm_published = False
        self._last_event_publish_error: BaseException | None = None

    @property
    def stage_task_id(self) -> str | None:
        return self._stage_task_id

    @property
    def progress(self) -> ProgressSnapshot | None:
        """Last committed progress fact (from ``PointCommitResult.progress`` or seed)."""
        return self._progress

    @property
    def last_committed(self) -> RecoveryPosition | None:
        """Last committed recovery position (never from local memory counting)."""
        return self._last_committed

    @property
    def last_success_position(self) -> RecoveryPosition | None:
        """Alias of ``last_committed`` for storage-failure reporting callers."""
        return self._last_committed

    @property
    def last_storage_failure(self) -> CheckpointStorageFailure | None:
        """Most recent storage failure record, including any callback errors."""
        return self._last_storage_failure

    @property
    def last_storage_failure_alarm_published(self) -> bool:
        """Whether the latest storage failure alarm was successfully published."""
        return self._last_storage_failure_alarm_published

    @property
    def last_event_publish_error(self) -> BaseException | None:
        """Most recent post-commit event sink error (never a storage failure)."""
        return self._last_event_publish_error

    def _is_cancelled(self) -> bool:
        token = self._cancellation_token
        if token is None:
            return False
        if bool(getattr(token, "is_cancelled", False)):
            return True
        raise_if_cancelled = getattr(token, "raise_if_cancelled", None)
        if callable(raise_if_cancelled):
            try:
                raise_if_cancelled()
            except MeasurementCancelled:
                return True
        return False

    def _ensure_initial_progress(self, stage_task_id: str) -> None:
        """Seed last committed facts once from store read_progress when available.

        This is read-only state used only to report the pre-commit position on
        failure and is never published as a measurement progress event.
        """
        if stage_task_id in self._initial_progress_tasks:
            return
        self._initial_progress_tasks.add(stage_task_id)
        read_progress = getattr(self._store, "read_progress", None)
        if not callable(read_progress):
            return
        try:
            snapshot = read_progress(stage_task_id)
        except builtins.Exception as read_error:
            # Optional seed read must never block or fail a subsequent commit attempt.
            _ = read_error
            return
        if (
            isinstance(snapshot, ProgressSnapshot)
            and snapshot.stage_task_id == stage_task_id
        ):
            self._progress = snapshot
            self._last_committed = snapshot.last_committed

    @staticmethod
    def _resolve_arguments(
        args: tuple[Any, ...],
        point_kw: CommittedPoint | None,
        stage_kw: str | None,
        default_stage: str | None,
    ) -> tuple[str, CommittedPoint]:
        positional_stage: str | None = None
        positional_point: CommittedPoint | None = None
        if len(args) == 2:
            if not isinstance(args[0], str):
                raise TypeError("two-argument form requires stage_task_id as first argument")
            positional_stage = args[0]
            positional_point = args[1]
        elif len(args) == 1:
            if isinstance(args[0], str):
                positional_stage = args[0]
            elif isinstance(args[0], CommittedPoint):
                positional_point = args[0]
            else:
                raise TypeError("point must be a CommittedPoint")
        elif len(args) > 2:
            raise TypeError("commit_point accepts at most two positional arguments")

        if positional_point is not None and point_kw is not None:
            raise TypeError("point was provided both positionally and by keyword")
        point = positional_point if positional_point is not None else point_kw
        if not isinstance(point, CommittedPoint):
            raise TypeError("point must be a CommittedPoint")

        stage_from_args = positional_stage if positional_stage is not None else stage_kw
        resolved_stage = stage_from_args or default_stage or point.point.stage_task_id
        parse_stage_task_id(resolved_stage)
        if resolved_stage != point.point.stage_task_id:
            raise ValueError("stage_task_id does not match point.point.stage_task_id")
        return resolved_stage, point

    def commit_point(
        self,
        *args: Any,
        point: CommittedPoint | None = None,
        stage_task_id: str | None = None,
        markers: CompletionMarkers,
        scan_round: ScanRound,
        cancelled: bool = False,
        realtime_data: Mapping[str, Any] | None = None,
        progress_stage: str | None = None,
        measurement: str | None = None,
        publish_realtime: bool = True,
        publish_progress: bool = True,
    ) -> PointCommitResult | None:
        """Commit a valid measured point or skip it without touching the store.

        Returns the store ``PointCommitResult`` on an executed commit (inspect
        ``accepted`` / ``idempotent_duplicate`` for duplicates), or ``None`` when
        the point is invalid, incomplete, lacks measured values, or is cancelled.
        Storage failures never return from this method normally: they notify
        callbacks/alarm and re-raise the original storage exception.
        """
        resolved_stage, resolved_point = self._resolve_arguments(
            args, point, stage_task_id, self._stage_task_id
        )
        if not isinstance(markers, CompletionMarkers):
            raise TypeError("markers must be a CompletionMarkers instance")
        if not isinstance(scan_round, ScanRound):
            raise TypeError("scan_round must be a ScanRound instance")
        if markers.stage_task_id != resolved_stage or scan_round.stage_task_id != resolved_stage:
            raise ValueError("markers/scan_round stage_task_id must match the target task")
        if markers.scan_round != scan_round.scan_round:
            raise ValueError("markers.scan_round must equal scan_round.scan_round")
        if resolved_point.point.scan_round != scan_round.scan_round:
            raise ValueError("point identity scan_round must match scan_round (new round per rescan)")

        if cancelled or self._is_cancelled() or not resolved_point.is_valid_measured_point:
            return None

        failure: CheckpointStorageFailure | None = None
        commit_error: BaseException | None = None
        result: PointCommitResult | None = None
        with self._lock:
            if self._progress is not None and self._progress.stage_task_id != resolved_stage:
                # Switching task scope must not carry another task's cached position.
                self._progress = None
                self._last_committed = None
            self._ensure_initial_progress(resolved_stage)
            before_progress = self._progress
            before_position = self._last_committed
            try:
                result = self._store.commit_point(
                    resolved_stage,
                    resolved_point,
                    markers=markers,
                    scan_round=scan_round,
                )
                if not isinstance(result, PointCommitResult):
                    raise TypeError("store.commit_point must return PointCommitResult")
                if result.stage_task_id != resolved_stage:
                    raise ValueError("store commit result belongs to a different stage task")
            except builtins.Exception as error:
                if isinstance(error, MeasurementCancelled):
                    raise
                failure = CheckpointStorageFailure(
                    stage_task_id=resolved_stage,
                    error=error,
                    last_committed=before_position,
                    progress=before_progress,
                    point=resolved_point.point,
                )
                self._last_storage_failure = failure
                commit_error = error
            else:
                self._progress = result.progress
                self._last_committed = result.last_committed

        # Callbacks and event sinks run strictly outside self._lock so shutdown or
        # cleanup paths can never contend on this adapter's commit lock.
        if commit_error is not None:
            self._handle_storage_failure(commit_error, failure)
            raise commit_error

        if result.accepted and not result.idempotent_duplicate:
            self._publish_success_events(
                resolved_point,
                result,
                realtime_data=realtime_data,
                progress_stage=progress_stage,
                measurement=measurement,
                publish_realtime=publish_realtime,
                publish_progress=publish_progress,
            )
        return result

    def _publish_success_events(
        self,
        point: CommittedPoint,
        result: PointCommitResult,
        *,
        realtime_data: Mapping[str, Any] | None,
        progress_stage: str | None,
        measurement: str | None,
        publish_realtime: bool,
        publish_progress: bool,
    ) -> None:
        if self._event_sink is None:
            return
        try:
            self._publish_success_events_inner(
                point,
                result,
                realtime_data=realtime_data,
                progress_stage=progress_stage,
                measurement=measurement,
                publish_realtime=publish_realtime,
                publish_progress=publish_progress,
            )
        except builtins.Exception as sink_error:
            # The point is already committed in SQLite; a UI/sink failure must not
            # make the caller believe the point failed to save.
            self._last_event_publish_error = sink_error

    def _publish_success_events_inner(
        self,
        point: CommittedPoint,
        result: PointCommitResult,
        *,
        realtime_data: Mapping[str, Any] | None,
        progress_stage: str | None,
        measurement: str | None,
        publish_realtime: bool,
        publish_progress: bool,
    ) -> None:
        snapshot = result.progress
        run_id, stage = parse_stage_task_id(result.stage_task_id)
        if publish_realtime:
            data = (
                dict(realtime_data)
                if realtime_data is not None
                else {
                    "frequency": point.point.frequency_ghz,
                    "point_kind": point.point.kind,
                    "values": dict(point.values),
                }
            )
            _publish(
                self._event_sink,
                RealtimeDataEvent(
                    run_id,
                    measurement=measurement or self._realtime_measurement or point.point.measurement_type,
                    data=data,
                ),
            )
        if publish_progress:
            planned = snapshot.planned_points_total
            fraction = (
                snapshot.committed_valid_points / planned if planned > 0 else 0.0
            )
            _publish(
                self._event_sink,
                ProgressEvent(
                    run_id,
                    fraction=fraction,
                    stage=progress_stage or self._progress_stage or stage,
                ),
            )

    @staticmethod
    def _attempt_safely(errors: list[BaseException], action: Callable[[], None]) -> None:
        try:
            action()
        except builtins.Exception as callback_error:
            errors.append(callback_error)

    def _handle_storage_failure(
        self, error: BaseException, failure: CheckpointStorageFailure | None
    ) -> None:
        if failure is None:
            return
        errors: list[BaseException] = []

        if self._on_storage_failure is not None:
            on_failure = self._on_storage_failure
            self._attempt_safely(
                errors,
                lambda: _invoke_storage_callback(on_failure, failure, shutdown=False),
            )

        if self._request_safety_shutdown is not None:
            on_shutdown = self._request_safety_shutdown
            self._attempt_safely(
                errors,
                lambda: _invoke_storage_callback(on_shutdown, failure, shutdown=True),
            )
        else:
            token = self._cancellation_token
            request_stop = getattr(token, "request_stop", None)
            if callable(request_stop):
                self._attempt_safely(
                    errors,
                    lambda: token.request_stop(
                        reason="checkpoint_storage_failure"
                    ),
                )

        alarm_published = False
        try:
            self._publish_alarm(error, failure)
            alarm_published = self._event_sink is not None
        except builtins.Exception as callback_error:
            errors.append(callback_error)

        for callback_error in errors:
            error.add_note(
                f"checkpoint storage-failure callback error ({type(callback_error).__name__}): "
                f"{callback_error}"
            )
        updated = replace(failure, callback_errors=tuple(errors))
        with self._lock:
            self._last_storage_failure = updated
            self._last_storage_failure_alarm_published = alarm_published

    @staticmethod
    def _format_identity(identity: LogicalPointIdentity | None) -> str:
        if identity is None:
            return "point=None"
        coords: list[str] = [f"freq={identity.frequency_ghz:g}GHz"]
        if identity.path is not None:
            coords.append(f"path={identity.path}")
        if identity.target_input_dbm is not None:
            coords.append(f"target_dbm={identity.target_input_dbm:g}")
        if identity.power_dbm is not None:
            coords.append(f"power_dbm={identity.power_dbm:g}")
        if identity.source_power_dbm is not None:
            coords.append(f"source_dbm={identity.source_power_dbm:g}")
        return f"round={identity.scan_round} " + " ".join(coords)

    def _publish_alarm(self, error: BaseException, failure: CheckpointStorageFailure) -> None:
        if self._event_sink is None:
            return
        run_id, _stage = parse_stage_task_id(failure.stage_task_id)
        last = failure.last_committed
        last_pos = (
            "none"
            if last is None
            else self._format_identity(last.point)
            + f" (valid_points={last.valid_points})"
        )
        attempted = self._format_identity(failure.point)
        message = (
            f"Checkpoint storage failed ({type(error).__name__}: {error}); "
            f"last committed position: {last_pos}; failed point: {attempted}"
        )
        _publish(self._event_sink, MessageEvent(run_id, message=message, level="error"))


# PointCheckpointAdapter is an equivalent descriptive alias for callers.
PointCheckpointAdapter = PointCommitAdapter
