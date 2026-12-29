"""S2.1 per-point checkpoint commit adapter and service wiring tests.

All tests run offline with simulated instruments, temporary SQLite stores and
controllable synchronization primitives (Events / threads, no sleep races and no
hardware or power-loss tests).
"""

from __future__ import annotations

import ast
from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from application.dto.measurement_events import (
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
)
from application.dto.resume import (
    CreateResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    PointCommitResult,
)
from application.measurements.amplifier_service import AmplifierMeasurementService
from application.measurements.cable_loss_service import CableLossService
from application.measurements.driver_mapping_service import DriverPowerMappingService
from application.ports.cancellation import CancellationToken
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    MeasurementSessionBinding,
)
from application.ports.resume_store import ResumeStoreError
from application.resume.checkpoint import (
    CheckpointStorageFailure,
    PointCheckpointAdapter,
    PointCheckpointPort,
    PointCommitAdapter,
)
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    STAGE_SPECS,
    CommittedPoint,
    CompletionMarkers,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    RecoveryPosition,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    build_stage_task_id,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.contract_doubles import amplifier_inputs
from tests.fakes import MainAmplifierPowerTestDouble


RUN_ID = "20261225T010203Z_abcd1234"
CREATED_AT = "2026-12-25T01:02:03Z"
ROUND_STARTED = "2026-12-25T01:02:04Z"
ROUND_ENDED = "2026-12-25T01:02:05Z"
CHECKPOINT_SOURCE = (
    Path(__file__).resolve().parents[1] / "application/resume/checkpoint.py"
)
_UNSET = object()


class _RecordingSink:
    def __init__(self, fail_alarm=False) -> None:
        self.events = []
        self.fail_alarm = fail_alarm
        self._lock = threading.Lock()

    def publish(self, event) -> None:
        with self._lock:
            if self.fail_alarm and isinstance(event, MessageEvent):
                raise RuntimeError("sink publish failed")
            self.events.append(event)

    def of_type(self, event_type):
        with self._lock:
            return [item for item in self.events if isinstance(item, event_type)]

    def snapshot(self):
        with self._lock:
            return list(self.events)


class _FakeInstrument(MainAmplifierPowerTestDouble):
    """Offline simulated instrument and safety cleanup port."""

    def __init__(self) -> None:
        self.operations = []

    def set_power(self, power):
        self.operations.append(("set_power", power))

    def set_frequency(self, frequency):
        self.operations.append(("set_frequency", frequency))

    def set_center_frequency(self, frequency):
        self.operations.append(("set_center_frequency", frequency))

    def set_span(self, span):
        self.operations.append(("set_span", span))

    def rf_output_on(self):
        self.operations.append(("rf_output_on",))

    def rf_output_off(self):
        self.operations.append(("rf_output_off",))

    def measure_power_with_average(self):
        return -10.0

    def setup_driver_amplifier_power(self):
        self.operations.append(("setup_driver_amplifier_power",))

    def power_on_driver(self):
        self.operations.append(("power_on_driver",))

    def power_off_driver(self):
        self.operations.append(("power_off_driver",))

    def setup_dut_power(self):
        self.operations.append(("setup_dut_power",))

    def power_on_sequence(self):
        self.operations.append(("power_on_sequence",))

    def power_off_sequence(self):
        self.operations.append(("power_off_sequence",))

    def read_voltage(self, *args, **kwargs):
        return 12.0

    def read_current(self, *args, **kwargs):
        return 1.0

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        self.operations.append(("cleanup", release_resources))
        if power_cleanup is not None:
            power_cleanup()
        status = CleanupStepStatus.PERFORMED
        return CleanupRecord(status, status, status)


def _grid(stage_task_id, stage, *, frequencies=(1.0, 2.0)):
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=tuple(frequencies),
            paths=("path1", "path2"),
        )
    if stage == "driver_mapping":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=tuple(frequencies),
            target_inputs_dbm=(-10.0, 0.0),
        )
    return PlannedMeasurementGrid(
        stage_task_id=stage_task_id,
        stage=stage,
        frequencies=tuple(frequencies),
        power_points_dbm=(-5.0, 0.0, 5.0),
    )


def _make_store(root, stage="amplifier", *, grid=None, run_id=RUN_ID):
    stage_task_id = build_stage_task_id(run_id, stage)
    store = SqliteResumeStore(Path(root) / f"{run_id}-{stage}.sqlite3")
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=grid if grid is not None else _grid(stage_task_id, stage),
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=stage_task_id,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="1.0",
                    body=b'{"stage": "test"}',
                ),
            ),
        )
    )
    return store, stage_task_id


def _identity(
    stage_task_id,
    *,
    stage="amplifier",
    scan_round=1,
    frequency=1.0,
    path="path1",
    target=-10.0,
    power=-5.0,
    kind=POINT_KIND_TARGET,
    source_power=-12.0,
):
    spec = STAGE_SPECS[stage]
    kwargs = dict(
        stage_task_id=stage_task_id,
        measurement_type=spec.measurement_type,
        scan_round=scan_round,
        frequency_ghz=frequency,
        kind=kind,
    )
    if kind == POINT_KIND_DRIVER_RAW:
        kwargs["source_power_dbm"] = source_power
    elif stage == "cable_loss":
        kwargs["path"] = path
    elif stage == "driver_mapping":
        kwargs["target_input_dbm"] = target
    else:
        kwargs["power_dbm"] = power
    return LogicalPointIdentity(**kwargs)


def _committed(
    stage_task_id,
    *,
    stage="amplifier",
    scan_round=1,
    frequency=1.0,
    path="path1",
    target=-10.0,
    power=-5.0,
    values=None,
    valid=True,
    complete=True,
    kind=POINT_KIND_TARGET,
    source_power=-12.0,
):
    identity = _identity(
        stage_task_id,
        stage=stage,
        scan_round=scan_round,
        frequency=frequency,
        path=path,
        target=target,
        power=power,
        kind=kind,
        source_power=source_power,
    )
    if values is None:
        values = {"gain_db": 20.0, "freq": frequency}
    return CommittedPoint(
        point=identity, values=values, valid=valid, complete=complete
    )


def _scan_round(stage_task_id, scan_round=1, status=ScanRoundStatus.IN_PROGRESS):
    ended_at = ROUND_ENDED if status is not ScanRoundStatus.IN_PROGRESS else None
    return ScanRound(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        status=status,
        started_at=ROUND_STARTED,
        ended_at=ended_at,
    )


def _markers(stage_task_id, scan_round=1, **kwargs):
    return CompletionMarkers(
        stage_task_id=stage_task_id, scan_round=scan_round, **kwargs
    )


def _table_rows(db_path, sql, params=()):
    with closing(sqlite3.connect(str(db_path))) as connection:
        return connection.execute(sql, params).fetchall()


def _stage_tables_snapshot(db_path, stage_task_id):
    result = {}
    for table in (
        "points",
        "progress_snapshots",
        "completion_markers",
        "scan_rounds",
        "stage_tasks",
    ):
        result[table] = _table_rows(
            db_path,
            f"SELECT * FROM {table} WHERE stage_task_id = ? ORDER BY rowid",
            (stage_task_id,),
        )
    return result


class _CountingStore:
    """Minimal in-memory fake store recording commit_point calls."""

    def __init__(self, *, fail=None, return_duplicate=False, progress_override=None):
        self.calls = []
        self.fail = fail
        self.return_duplicate = return_duplicate
        self.progress_override = progress_override
        self.count = 0

    def commit_point(self, stage_task_id, point, *, markers, scan_round):
        self.calls.append((stage_task_id, point, markers, scan_round))
        if self.fail is not None:
            raise self.fail
        identity = point.point
        position = RecoveryPosition(
            stage_task_id=stage_task_id,
            scan_round=identity.scan_round,
            point=identity,
            valid_points=self.count,
        )
        progress = self.progress_override or ProgressSnapshot(
            stage_task_id=stage_task_id,
            scan_round=identity.scan_round,
            planned_points_total=10,
            committed_valid_points=self.count,
            markers=markers,
            last_committed=position,
        )
        return PointCommitResult(
            stage_task_id=stage_task_id,
            accepted=not self.return_duplicate,
            idempotent_duplicate=self.return_duplicate,
            last_committed=progress.last_committed,
            progress=progress,
        )


class CheckpointAdapterContractTests(unittest.TestCase):
    def test_public_aliases_and_protocol(self):
        self.assertIs(PointCheckpointAdapter, PointCommitAdapter)
        adapter = PointCommitAdapter(_CountingStore())
        self.assertIsInstance(adapter, PointCheckpointPort)

    def test_module_does_not_import_instrument_sqlite_or_infrastructure(self):
        tree = ast.parse(CHECKPOINT_SOURCE.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        roots = {name.split(".")[0] for name in imported}
        self.assertTrue(
            roots.isdisjoint({"instrument", "infrastructure", "app", "sqlite3"})
        )
        self.assertFalse(
            {
                "application.ports.measurement_instrument",
                "application.ports.measurement_session",
            }
            & imported
        )

    def test_source_does_not_reference_lease_reconcile_delete_or_session_reconcile(self):
        source = CHECKPOINT_SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        referenced = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                referenced.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced.add(node.attr)
        forbidden = {
            "ResumeSessionLease",
            "retire_unfinished_task",
            "reconcile_unclosed_attempts",
            "_reconcile_unclosed_attempts_with_lease",
            "close_stale_active_attempts",
            "discard_run",
            "delete_task",
        }
        self.assertTrue(referenced.isdisjoint(forbidden))
        self.assertNotIn("management_service", source)
        self.assertNotIn("session_ownership", source)

    def test_constructor_validation(self):
        with self.assertRaises(TypeError):
            PointCommitAdapter(object())
        store = _CountingStore()
        with self.assertRaises(TypeError):
            PointCommitAdapter(store, event_sink=object())
        with self.assertRaises(TypeError):
            PointCommitAdapter(store, on_storage_failure="not-callable")
        with self.assertRaises(TypeError):
            PointCommitAdapter(store, request_safety_shutdown=object())
        with self.assertRaises(ValueError):
            PointCommitAdapter(store, stage_task_id="bad-id")


class CheckpointIdempotencyAndRoundTests(unittest.TestCase):
    def test_same_logical_point_twice_counts_once_and_new_round_counts_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp)
            sink = _RecordingSink()
            adapter = PointCommitAdapter(
                store, event_sink=sink, stage_task_id=stage_task_id
            )
            round1 = _scan_round(stage_task_id, 1)
            markers1 = _markers(stage_task_id, 1)
            point = _committed(
                stage_task_id, power=-5.0, values={"gain_db": 19.5}
            )

            first = adapter.commit_point(
                point, markers=markers1, scan_round=round1
            )
            self.assertIsNotNone(first)
            self.assertTrue(first.accepted)
            self.assertFalse(first.idempotent_duplicate)
            self.assertEqual(adapter.progress.committed_valid_points, 1)
            progress_before_retry = adapter.progress
            position_before_retry = adapter.last_committed
            events_before_retry = sink.snapshot()

            # Store-returned duplicate must not emit a new success save notification.
            second = adapter.commit_point(
                point, markers=markers1, scan_round=round1
            )
            self.assertIsNotNone(second)
            self.assertFalse(second.accepted)
            self.assertTrue(second.idempotent_duplicate)
            self.assertEqual(second.progress.committed_valid_points, 1)
            self.assertEqual(adapter.progress, progress_before_retry)
            self.assertEqual(adapter.last_committed, position_before_retry)
            self.assertEqual(sink.snapshot(), events_before_retry)

            persisted = store.load_task(stage_task_id)
            self.assertEqual(len(persisted.points), 1)
            self.assertEqual(
                persisted.summary.progress.committed_valid_points, 1
            )
            rows = _table_rows(
                store.database_path,
                "SELECT COUNT(*) FROM points WHERE stage_task_id = ?",
                (stage_task_id,),
            )
            self.assertEqual(rows[0][0], 1)

            # Cross-round rescan is a new logical identity and a new scan round.
            round2 = _scan_round(stage_task_id, 2)
            markers2 = _markers(stage_task_id, 2)
            point_r2 = _committed(
                stage_task_id,
                scan_round=2,
                power=-5.0,
                values={"gain_db": 21.0},
            )
            third = adapter.commit_point(
                point_r2, markers=markers2, scan_round=round2
            )
            self.assertIsNotNone(third)
            self.assertTrue(third.accepted)
            self.assertEqual(third.progress.committed_valid_points, 1)
            self.assertEqual(third.progress.scan_round, 2)
            self.assertEqual(adapter.last_committed.point.scan_round, 2)
            self.assertEqual(len(store.load_task(stage_task_id).points), 2)
            self.assertEqual(len(sink.of_type(ProgressEvent)), 2)
            self.assertEqual(len(sink.of_type(RealtimeDataEvent)), 2)
            self.assertAlmostEqual(
                sink.of_type(ProgressEvent)[-1].fraction, 1 / 6
            )

    def test_point_round_must_match_scan_round_argument(self):
        store = _CountingStore()
        adapter = PointCommitAdapter(store)
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        with self.assertRaises(ValueError):
            adapter.commit_point(
                _committed(stage_task_id, scan_round=1),
                markers=_markers(stage_task_id, 1),
                scan_round=_scan_round(stage_task_id, 2),
            )
        self.assertEqual(store.calls, [])

    def test_progress_and_markers_come_only_from_store_result(self):
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        fake_markers = _markers(
            stage_task_id, completed_frequencies=(2.0,)
        )
        pos = RecoveryPosition(
            stage_task_id=stage_task_id,
            scan_round=1,
            point=_identity(stage_task_id, frequency=2.0),
            valid_points=7,
        )
        store_progress = ProgressSnapshot(
            stage_task_id=stage_task_id,
            scan_round=1,
            planned_points_total=12,
            committed_valid_points=7,
            markers=fake_markers,
            last_committed=pos,
        )
        store = _CountingStore(progress_override=store_progress)
        sink = _RecordingSink()
        adapter = PointCommitAdapter(store, event_sink=sink)
        result = adapter.commit_point(
            _committed(stage_task_id),
            markers=_markers(stage_task_id),
            scan_round=_scan_round(stage_task_id),
        )
        self.assertIs(adapter.progress, store_progress)
        self.assertIs(adapter.last_committed, pos)
        self.assertEqual(adapter.progress.markers, fake_markers)
        self.assertEqual(result.progress.markers, fake_markers)
        progress_events = sink.of_type(ProgressEvent)
        self.assertEqual(len(progress_events), 1)
        self.assertAlmostEqual(progress_events[0].fraction, 7 / 12)

    def test_driver_raw_point_persists_without_advancing_target_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp, stage="driver_mapping")
            adapter = PointCommitAdapter(store, stage_task_id=stage_task_id)
            raw = _committed(
                stage_task_id,
                stage="driver_mapping",
                kind=POINT_KIND_DRIVER_RAW,
                source_power=-18.5,
                values={
                    "source_power_dbm": -18.5,
                    "driver_output_power_dbm": 1.5,
                    "gain_db": 20.0,
                    "analyzer_raw_dbm": -8.5,
                },
            )
            result = adapter.commit_point(
                raw,
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
            self.assertTrue(result.accepted)
            self.assertEqual(result.progress.committed_valid_points, 0)
            self.assertEqual(
                adapter.last_committed.point.kind, POINT_KIND_DRIVER_RAW
            )
            self.assertEqual(len(store.load_task(stage_task_id).points), 1)

    def test_old_round_write_rejected_by_store_is_not_reported_as_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp)
            sink = _RecordingSink()
            adapter = PointCommitAdapter(
                store, event_sink=sink, stage_task_id=stage_task_id
            )
            self.assertIsNotNone(
                adapter.commit_point(
                    _committed(stage_task_id, scan_round=2),
                    markers=_markers(stage_task_id, 2),
                    scan_round=_scan_round(stage_task_id, 2),
                )
            )
            position_before = adapter.last_committed
            events_before = sink.snapshot()
            with self.assertRaises(ResumeStoreError):
                adapter.commit_point(
                    _committed(stage_task_id, scan_round=1),
                    markers=_markers(stage_task_id, 1),
                    scan_round=_scan_round(stage_task_id, 1),
                )
            self.assertEqual(adapter.last_committed, position_before)
            self.assertEqual(len(sink.of_type(RealtimeDataEvent)), 1)
            self.assertEqual(len(sink.of_type(ProgressEvent)), 1)
            new_events = sink.snapshot()[len(events_before):]
            self.assertEqual(len(new_events), 1)
            self.assertIsInstance(new_events[0], MessageEvent)
            self.assertEqual(new_events[0].level, "error")


class CheckpointInvalidAndCancelledTests(unittest.TestCase):
    def test_invalid_incomplete_empty_and_cancelled_points_not_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp)
            sink = _RecordingSink()
            token = CancellationToken()
            adapter = PointCommitAdapter(
                store,
                event_sink=sink,
                stage_task_id=stage_task_id,
                cancellation_token=token,
            )
            cases = [
                _committed(stage_task_id, power=-5.0, valid=False),
                _committed(stage_task_id, power=0.0, complete=False),
                _committed(
                    stage_task_id, power=5.0, valid=False, complete=False
                ),
                _committed(
                    stage_task_id,
                    power=-5.0,
                    values={},
                    valid=True,
                    complete=True,
                ),
                _committed(stage_task_id, power=0.0, values={"gain_db": None}),
            ]
            for case in cases:
                result = adapter.commit_point(
                    case,
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                )
                self.assertIsNone(result)

            # Explicit cancelled flag on an otherwise valid point.
            self.assertIsNone(
                adapter.commit_point(
                    _committed(stage_task_id, power=-5.0),
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                    cancelled=True,
                )
            )

            # Cancelled token returns None without committing (no raise_if_cancelled used).
            token.cancel(reason="operator_stop")
            self.assertIsNone(
                adapter.commit_point(
                    _committed(stage_task_id, power=-5.0),
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                )
            )

            self.assertEqual(store.load_task(stage_task_id).points, ())
            progress = store.read_progress(stage_task_id)
            self.assertEqual(progress.committed_valid_points, 0)
            self.assertEqual(progress.markers, _markers(stage_task_id))
            self.assertEqual(sink.of_type(RealtimeDataEvent), [])
            self.assertEqual(sink.of_type(ProgressEvent), [])
            self.assertEqual(sink.of_type(MessageEvent), [])
            self.assertIsNone(adapter.last_committed)
            self.assertIsNone(adapter.last_storage_failure)


class CheckpointEventAndArgumentFormTests(unittest.TestCase):
    def test_positional_stage_and_keyword_call_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp)
            adapter = PointCommitAdapter(store)
            first = adapter.commit_point(
                stage_task_id,
                _committed(stage_task_id, power=-5.0),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
            self.assertTrue(first.accepted)
            second = adapter.commit_point(
                point=_committed(stage_task_id, power=0.0),
                stage_task_id=stage_task_id,
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
            self.assertTrue(second.accepted)
            self.assertEqual(adapter.progress.committed_valid_points, 2)

    def test_post_commit_event_sink_error_does_not_report_save_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp)
            sink = _RecordingSink()

            def failing_publish(event):
                raise RuntimeError("GUI bridge disconnected")

            sink.publish = failing_publish
            adapter = PointCommitAdapter(store, event_sink=sink, stage_task_id=stage_task_id)
            result = adapter.commit_point(
                _committed(stage_task_id),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
            self.assertIsNotNone(result)
            self.assertTrue(result.accepted)
            self.assertEqual(len(store.load_task(stage_task_id).points), 1)
            self.assertIsInstance(adapter.last_event_publish_error, RuntimeError)
            self.assertIsNone(adapter.last_storage_failure)

    def test_fake_store_commit_point_never_called_for_invalid_or_cancelled(self):
        store = _CountingStore()
        sink = _RecordingSink()
        adapter = PointCommitAdapter(store, event_sink=sink)
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        for case in (
            _committed(stage_task_id, valid=False),
            _committed(stage_task_id, complete=False),
            _committed(stage_task_id, values={}),
        ):
            self.assertIsNone(
                adapter.commit_point(
                    case,
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                )
            )
        self.assertIsNone(
            adapter.commit_point(
                _committed(stage_task_id),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
                cancelled=True,
            )
        )
        self.assertEqual(store.calls, [])
        self.assertEqual(sink.snapshot(), [])

    def test_token_raise_if_cancelled_skips_commit_without_storage_failure(self):
        store = _CountingStore()
        sink = _RecordingSink()
        token = CancellationToken()

        class _RaiseOnlyToken:
            def raise_if_cancelled(self):
                token.raise_if_cancelled()

        adapter = PointCommitAdapter(
            store, event_sink=sink, cancellation_token=_RaiseOnlyToken()
        )
        token.cancel(reason="manual_stop")
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        self.assertIsNone(
            adapter.commit_point(
                _committed(stage_task_id),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
        )
        self.assertEqual(store.calls, [])
        self.assertIsNone(adapter.last_storage_failure)
        self.assertEqual(sink.snapshot(), [])


class CheckpointStorageFailureTests(unittest.TestCase):
    def test_real_sqlite_transaction_rollback_preserves_snapshot_and_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp)
            sink = _RecordingSink()
            failures = []
            shutdowns = []
            adapter = PointCommitAdapter(
                store,
                event_sink=sink,
                stage_task_id=stage_task_id,
                on_storage_failure=lambda failure: failures.append(failure),
                request_safety_shutdown=lambda: shutdowns.append("shutdown"),
            )
            round1 = _scan_round(stage_task_id, 1)
            markers1 = _markers(stage_task_id, 1)

            committed_one = adapter.commit_point(
                _committed(
                    stage_task_id, power=-5.0, values={"gain_db": 20.0}
                ),
                markers=markers1,
                scan_round=round1,
            )
            committed_two = adapter.commit_point(
                _committed(
                    stage_task_id, power=0.0, values={"gain_db": 19.2}
                ),
                markers=markers1,
                scan_round=round1,
            )
            self.assertTrue(committed_one.accepted and committed_two.accepted)

            position_before = adapter.last_committed
            progress_before = adapter.progress
            db_before = _stage_tables_snapshot(
                store.database_path, stage_task_id
            )
            events_before = sink.snapshot()

            def failing_write_progress(connection, **kwargs):
                # Mutate progress inside the open SQLite transaction first, then
                # raise so real rollback is required to restore the snapshot.
                connection.execute(
                    "UPDATE progress_snapshots SET updated_at = ? "
                    "WHERE stage_task_id = ?",
                    ("2026-12-25T09:59:59Z", stage_task_id),
                )
                raise sqlite3.OperationalError("injected disk I/O error")

            with patch.object(
                store, "_write_progress", failing_write_progress
            ):
                with self.assertRaises(ResumeStoreError) as caught:
                    adapter.commit_point(
                        _committed(
                            stage_task_id,
                            power=5.0,
                            values={"gain_db": 15.0},
                        ),
                        markers=_markers(
                            stage_task_id, completed_frequencies=(1.0,)
                        ),
                        scan_round=round1,
                        realtime_data={"power_dbm": 5.0},
                        progress_stage="amplifier",
                    )
            self.assertIn("injected disk I/O error", str(caught.exception))
            self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)

            # 1) Database rolled back to exact pre-commit row snapshot.
            self.assertEqual(
                _stage_tables_snapshot(store.database_path, stage_task_id),
                db_before,
            )
            # 2) Last successful position / progress unchanged.
            self.assertEqual(adapter.last_committed, position_before)
            self.assertEqual(adapter.progress, progress_before)
            self.assertEqual(adapter.progress.committed_valid_points, 2)
            self.assertEqual(adapter.last_committed.point.power_dbm, 0.0)
            # 3) First-class callbacks fired and received pre-commit position.
            self.assertEqual(len(failures), 1)
            self.assertIs(failures[0].error, caught.exception)
            self.assertEqual(failures[0].last_committed, position_before)
            self.assertEqual(failures[0].progress, progress_before)
            self.assertEqual(failures[0].point.power_dbm, 5.0)
            self.assertEqual(shutdowns, ["shutdown"])
            self.assertIsNotNone(adapter.last_storage_failure)
            self.assertIs(adapter.last_storage_failure.error, caught.exception)
            self.assertEqual(adapter.last_storage_failure.callback_errors, ())
            # 4) Alarm emitted, NO new realtime/progress success events for failed point.
            new_events = sink.snapshot()[len(events_before):]
            self.assertEqual(len(new_events), 1)
            self.assertIsInstance(new_events[0], MessageEvent)
            self.assertEqual(new_events[0].level, "error")
            self.assertIn("failed point:", new_events[0].message)
            self.assertIn("power_dbm=5", new_events[0].message)
            self.assertIn("power_dbm=0", new_events[0].message)
            self.assertEqual(len(sink.of_type(RealtimeDataEvent)), 2)
            self.assertEqual(len(sink.of_type(ProgressEvent)), 2)

            # 5) Recovery after failure works on the same adapter/store.
            fourth = adapter.commit_point(
                _committed(stage_task_id, power=5.0, values={"gain_db": 16.0}),
                markers=markers1,
                scan_round=round1,
            )
            self.assertTrue(fourth.accepted)
            self.assertEqual(adapter.progress.committed_valid_points, 3)

    def test_callback_exceptions_do_not_mask_original_storage_error(self):
        original_error = ResumeStoreError("commit exploded")
        failures_seen = []
        shutdown_args = []

        def raising_on_failure(failure):
            failures_seen.append(failure)
            raise RuntimeError("callback boom")

        def raising_shutdown(*args, **kwargs):
            shutdown_args.append((args, kwargs))
            raise ValueError("shutdown signal boom")

        store = _CountingStore(fail=original_error)
        sink = _RecordingSink(fail_alarm=True)
        adapter = PointCommitAdapter(
            store,
            event_sink=sink,
            on_storage_failure=raising_on_failure,
            request_safety_shutdown=raising_shutdown,
        )
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        with self.assertRaises(ResumeStoreError) as caught:
            adapter.commit_point(
                _committed(stage_task_id),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
        self.assertIs(caught.exception, original_error)
        self.assertEqual(len(failures_seen), 1)
        self.assertEqual(len(shutdown_args), 1)
        self.assertEqual(len(adapter.last_storage_failure.callback_errors), 3)
        self.assertEqual(sink.of_type(RealtimeDataEvent), [])
        self.assertEqual(sink.of_type(ProgressEvent), [])
        self.assertEqual(sink.of_type(MessageEvent), [])

    def test_on_storage_failure_signature_variants(self):
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")

        def run_case(callback):
            original = RuntimeError("storage failure for signature test")
            adapter = PointCommitAdapter(
                _CountingStore(fail=original),
                on_storage_failure=callback,
            )
            with self.assertRaises(RuntimeError) as caught:
                adapter.commit_point(
                    _committed(stage_task_id),
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                )
            self.assertIs(caught.exception, original)
            return original

        bucket_error = []
        original = run_case(lambda error: bucket_error.append(error))
        self.assertEqual(bucket_error, [original])

        bucket_pair = []
        original_pair = run_case(
            lambda err, pos: bucket_pair.append((err, pos))
        )
        self.assertIs(bucket_pair[0][0], original_pair)
        self.assertIsNone(bucket_pair[0][1])

        bucket_context = []
        original_ctx = run_case(lambda failure: bucket_context.append(failure))
        self.assertIsInstance(bucket_context[0], CheckpointStorageFailure)
        self.assertIs(bucket_context[0].error, original_ctx)

        bucket_zero = []
        run_case(lambda: bucket_zero.append("called"))
        self.assertEqual(bucket_zero, ["called"])

    def test_seed_progress_keeps_resumed_last_position_on_first_commit_failure(self):
        original = ResumeStoreError("transaction rolled back")
        store = _CountingStore(fail=original)
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        good_pos = RecoveryPosition(
            stage_task_id=stage_task_id,
            scan_round=1,
            point=_identity(stage_task_id),
            valid_points=1,
        )
        seed = ProgressSnapshot(
            stage_task_id=stage_task_id,
            scan_round=1,
            planned_points_total=4,
            committed_valid_points=1,
            markers=_markers(stage_task_id),
            last_committed=good_pos,
        )
        adapter = PointCommitAdapter(
            store, initial_progress=seed, stage_task_id=stage_task_id
        )
        with self.assertRaises(ResumeStoreError):
            adapter.commit_point(
                _committed(stage_task_id, power=0.0),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
        self.assertEqual(adapter.last_committed, good_pos)
        self.assertEqual(adapter.last_storage_failure.last_committed, good_pos)

    def test_shutdown_callback_with_token_requests_stop(self):
        original = ResumeStoreError("disk full")
        store = _CountingStore(fail=original)
        token = CancellationToken()
        adapter = PointCommitAdapter(
            store, cancellation_token=token
        )
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        with self.assertRaises(ResumeStoreError):
            adapter.commit_point(
                _committed(stage_task_id),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "checkpoint_storage_failure")


class _ControllableSlowStore:
    """Store wrapper blocking commit_point until release_write is set."""

    def __init__(self, inner):
        self._inner = inner
        self.entered_write = threading.Event()
        self.release_write = threading.Event()
        self.commit_finished = threading.Event()
        self.block_writes = False
        self.write_started_while_blocked = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def commit_point(self, *args, **kwargs):
        if self.block_writes:
            self.entered_write.set()
            released = self.release_write.wait(10.0)
            if not released:
                raise TimeoutError("test did not release slow database write")
        result = self._inner.commit_point(*args, **kwargs)
        self.commit_finished.set()
        return result


class CheckpointSafetyCleanupNonBlockingTests(unittest.TestCase):
    def _make_cable_service(self, checkpoint, **kwargs):
        config = {
            "test_frequencies": [1.0, 2.0],
            "driver_enabled": False,
            "attenuator": {"type": "0dB"},
        }
        instrument = _FakeInstrument()
        service = CableLossService(
            config,
            instrument,
            run_id=RUN_ID,
            safety_cleanup=instrument,
            settle_delay_s=0.0,
            sleep_fn=lambda seconds: None,
            checkpoint=checkpoint,
            **kwargs,
        )
        return service, instrument

    def test_cleanup_completes_while_checkpoint_write_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            inner_store, stage_task_id = _make_store(tmp, stage="cable_loss")
            slow_store = _ControllableSlowStore(inner_store)
            sink = _RecordingSink()
            shutdown_calls = []

            adapter = PointCommitAdapter(
                slow_store,
                event_sink=sink,
                stage_task_id=stage_task_id,
                request_safety_shutdown=lambda *args, **kwargs: shutdown_calls.append(
                    "stop"
                ),
            )
            service, instrument = self._make_cable_service(adapter)
            self.assertIsInstance(service.session, MeasurementSessionBinding)

            slow_store.block_writes = True
            errors = []

            def run_commit():
                try:
                    adapter.commit_point(
                        _committed(
                            stage_task_id,
                            stage="cable_loss",
                            path="path1",
                            frequency=1.0,
                        ),
                        markers=_markers(
                            stage_task_id,
                            completed_path_frequencies=(("path1", 1.0),),
                        ),
                        scan_round=_scan_round(stage_task_id, 1),
                    )
                except Exception as exc:
                    errors.append(exc)

            worker = threading.Thread(target=run_commit, daemon=True)
            worker.start()
            cleanup_done = threading.Event()
            cleanup_outcome = []

            try:
                self.assertTrue(
                    slow_store.entered_write.wait(5.0),
                    "checkpoint write never entered database",
                )
                self.assertFalse(slow_store.release_write.is_set())
                self.assertFalse(slow_store.commit_finished.is_set())
                self.assertTrue(worker.is_alive())
                self.assertEqual(instrument.operations, [])

                def run_cleanup():
                    try:
                        service.request_safety_shutdown()
                        record = service.cleanup()
                        cleanup_outcome.append(record)
                    except Exception as exc:
                        cleanup_outcome.append(exc)
                    finally:
                        cleanup_done.set()

                cleaner = threading.Thread(target=run_cleanup, daemon=True)
                cleaner.start()
                cleaner.join(timeout=5.0)

                # Cleanup must finish before the blocked DB write is released.
                self.assertTrue(
                    cleanup_done.is_set(),
                    "Safety cleanup was blocked by checkpoint database write",
                )
                self.assertEqual(len(cleanup_outcome), 1)
                self.assertIsInstance(cleanup_outcome[0], CleanupRecord)
                self.assertTrue(cleanup_outcome[0].succeeded)
                self.assertTrue(service.cancellation_token.is_cancelled)
                self.assertIn(
                    ("cleanup", True), instrument.operations
                )
                self.assertFalse(
                    slow_store.commit_finished.is_set(),
                    "Cleanup must not have waited for DB write completion",
                )
            finally:
                slow_store.release_write.set()
                worker.join(timeout=5.0)

            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(slow_store.commit_finished.is_set())
            self.assertEqual(shutdown_calls, [])
            # Commit finished after cleanup completed.
            progress = inner_store.read_progress(stage_task_id)
            self.assertEqual(progress.committed_valid_points, 1)

    def test_storage_failure_with_service_shutdown_callback_cleans_up_without_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            inner_store, stage_task_id = _make_store(tmp, stage="cable_loss")
            service, instrument = self._make_cable_service(None)
            adapter = PointCommitAdapter(
                inner_store,
                on_storage_failure=lambda failure: service.request_safety_shutdown(failure),
                request_safety_shutdown=lambda failure: service.request_safety_shutdown(failure),
                stage_task_id=stage_task_id,
            )
            service.checkpoint = adapter
            with patch.object(
                inner_store,
                "_write_progress",
                side_effect=ResumeStoreError("simulated commit failure"),
            ):
                with self.assertRaises(ResumeStoreError):
                    adapter.commit_point(
                        _committed(
                            stage_task_id,
                            stage="cable_loss",
                            path="path1",
                            frequency=1.0,
                        ),
                        markers=_markers(stage_task_id),
                        scan_round=_scan_round(stage_task_id),
                    )
            self.assertTrue(service.cancellation_token.is_cancelled)
            # Adapter itself never called cleanup on hardware/instrument.
            self.assertEqual(instrument.operations, [])
            record = service._cleanup()
            self.assertTrue(record.succeeded)
            self.assertEqual(
                instrument.operations, [("cleanup", True)]
            )
            self.assertEqual(
                inner_store.load_task(stage_task_id).points, ()
            )

    def test_last_committed_read_does_not_block_on_inflight_write_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            inner_store, stage_task_id = _make_store(tmp, stage="cable_loss")
            slow_store = _ControllableSlowStore(inner_store)
            adapter = PointCommitAdapter(
                slow_store, stage_task_id=stage_task_id
            )
            committed = adapter.commit_point(
                _committed(
                    stage_task_id, stage="cable_loss", path="path1", frequency=1.0
                ),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
            self.assertTrue(committed.accepted)
            expected_position = adapter.last_committed
            self.assertIsNotNone(expected_position)

            slow_store.block_writes = True
            worker = threading.Thread(
                target=lambda: adapter.commit_point(
                    _committed(
                        stage_task_id,
                        stage="cable_loss",
                        path="path2",
                        frequency=2.0,
                    ),
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                ),
                daemon=True,
            )
            read_done = threading.Event()
            observed = []
            worker.start()

            try:
                self.assertTrue(slow_store.entered_write.wait(5.0))
                # Holding self._lock inside commit_point: status reads must not block.

                def read_position():
                    observed.append(adapter.last_committed)
                    observed.append(adapter.progress)
                    read_done.set()

                reader = threading.Thread(target=read_position, daemon=True)
                reader.start()
                reader.join(timeout=2.0)
                self.assertTrue(
                    read_done.is_set(),
                    "Reading last committed position blocked on in-flight DB write",
                )
                self.assertEqual(observed[0], expected_position)
                self.assertEqual(observed[1].committed_valid_points, 1)
            finally:
                slow_store.release_write.set()
                worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())


class ServiceBaseCheckpointWiringTests(unittest.TestCase):
    @staticmethod
    def _driver_config():
        return {
            "test_frequencies": [1.0],
            "attenuator": {"type": "0dB"},
            "signal_source": {
                "power_scan_plans": [
                    {"start_power": -20.0, "step": 1.0, "stop_power": -10.0}
                ]
            },
            "max_dut_input_power": 20.0,
            "driver_gain_estimate_db": 20.0,
            "driver_max_input_power": 0.0,
        }

    @staticmethod
    def _build_services(instrument, common, checkpoint_marker):
        extra = (
            {"checkpoint": checkpoint_marker}
            if checkpoint_marker is not _UNSET
            else {}
        )
        amp_inputs = amplifier_inputs(
            attenuator_db=0.0, supplies=(("PS1", "CH1"),)
        )
        cable = CableLossService(
            {"test_frequencies": [1.0], "driver_enabled": False},
            instrument,
            safety_cleanup=instrument,
            **common,
            **extra,
        )
        driver = DriverPowerMappingService(
            ServiceBaseCheckpointWiringTests._driver_config(),
            instrument,
            {"cable_losses": {}},
            safety_cleanup=instrument,
            **common,
            **extra,
        )
        amp = AmplifierMeasurementService(
            amp_inputs,
            instrument,
            {"cable_losses": {}},
            None,
            safety_cleanup=instrument,
            **common,
            **extra,
        )
        return cable, driver, amp

    def test_optional_checkpoint_injection_across_all_three_services(self):
        common = dict(
            run_id=RUN_ID, settle_delay_s=0.0, sleep_fn=lambda s: None
        )
        adapter = PointCommitAdapter(_CountingStore())
        with_checkpoint = self._build_services(
            _FakeInstrument(), common, adapter
        )
        for service in with_checkpoint:
            self.assertIs(service.checkpoint, adapter)

        legacy_services = self._build_services(
            _FakeInstrument(), common, _UNSET
        )
        for service in legacy_services:
            self.assertIsNone(service.checkpoint)
            self.assertIsNone(
                service._commit_checkpoint(
                    object(), markers=None, scan_round=None
                )
            )

    def test_service_checkpoint_validation_and_delegation_to_real_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage_task_id = _make_store(tmp, stage="cable_loss")
            config = {"test_frequencies": [1.0, 2.0], "driver_enabled": False}
            instrument = _FakeInstrument()
            common = dict(
                run_id=RUN_ID,
                safety_cleanup=instrument,
                settle_delay_s=0.0,
                sleep_fn=lambda s: None,
            )
            with self.assertRaises(TypeError):
                CableLossService(
                    config, instrument, checkpoint=object(), **common
                )

            adapter = PointCommitAdapter(store, stage_task_id=stage_task_id)
            service = CableLossService(
                config, instrument, checkpoint=adapter, **common
            )
            outcome = service._commit_checkpoint(
                _committed(stage_task_id, stage="cable_loss"),
                markers=_markers(stage_task_id),
                scan_round=_scan_round(stage_task_id),
            )
            self.assertIsNotNone(outcome)
            self.assertTrue(outcome.accepted)
            self.assertEqual(len(store.load_task(stage_task_id).points), 1)

            # Service cancellation token prevents delegation commit before checkpoint.
            service.cancellation_token.cancel(reason="user_stop")
            self.assertIsNone(
                service._commit_checkpoint(
                    _committed(stage_task_id, stage="cable_loss", power=0.0),
                    markers=_markers(stage_task_id),
                    scan_round=_scan_round(stage_task_id),
                )
            )
            self.assertEqual(len(store.load_task(stage_task_id).points), 1)


if __name__ == "__main__":
    unittest.main()
