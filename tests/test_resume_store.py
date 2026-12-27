"""S1.2 续测 SQLite 存档适配器行为测试（逐点事务、冻结正文、阶段隔离）。"""

from contextlib import closing, contextmanager
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
    PointCommitResult,
)
from application.ports.resume_store import (
    ResumeStoreCorruptionError,
    ResumeStoreError,
)
from application.run_service import RunIntegrityError, verify_stage_task_config_snapshot
from domain.resume.models import (
    DELIVERY_CONFLICT_HANDLING_STEP,
    DELIVERY_CONFLICT_REASON,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    DeliveryFacts,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProtectionRecord,
    RecoveryRecord,
    ResumeContractError,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TASK_SCOPED_TABLES,
    TaskDeliveryStatus,
    build_stage_task_id,
)
from infrastructure.persistence import resume_schema
from infrastructure.persistence.resume_files import (
    backup_resume_database,
    build_stage_config_document_body,
    canonical_json_bytes,
    read_frozen_document_from_file,
    resume_companion_paths,
    resume_files_present,
    resume_store_path,
)
from infrastructure.persistence.run_directory import RunDirectoryLayout
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


RUN_ID = "20261223T010203Z_abcd1234"
CREATED_AT = "2026-12-23T01:02:03Z"
ROUND_STARTED = "2026-12-23T01:02:04Z"
ROUND_ENDED = "2026-12-23T01:02:05Z"
RUN_CONFIG = {
    "schema_version": 1,
    "run_id": RUN_ID,
    "test_plan": {"schema_version": "1.1"},
    "run_mapping": {"schema_version": "1.1"},
}
HARDWARE_CONFIG = {"schema_version": 1, "signal_generator": {"resource": "SIM::SG"}}


def _store(directory, *, journal_mode=None, read_only=False, create_schema=True):
    return SqliteResumeStore(
        Path(directory) / "resume.sqlite3",
        journal_mode=journal_mode,
        read_only=read_only,
        create_schema=create_schema,
    )


def _config_document(stage_task_id, body=None):
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=(
            build_stage_config_document_body(RUN_CONFIG, HARDWARE_CONFIG)
            if body is None
            else body
        ),
    )


def _calibration_document(stage_task_id, body=b'{"cable1": 1.0}'):
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=FrozenDocumentKind.CALIBRATION,
        schema_version="1.0",
        body=body,
    )


def _grid(
    stage_task_id,
    stage,
    *,
    frequencies=None,
    paths=None,
    targets=None,
    powers=None,
):
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=tuple(frequencies if frequencies is not None else (1.0, 2.0)),
            paths=tuple(paths if paths is not None else ("path1", "path2")),
        )
    if stage == "driver_mapping":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=tuple(frequencies if frequencies is not None else (1.0, 2.0)),
            target_inputs_dbm=tuple(targets if targets is not None else (-10.0,)),
        )
    return PlannedMeasurementGrid(
        stage_task_id=stage_task_id,
        stage=stage,
        frequencies=tuple(frequencies if frequencies is not None else (1.0, 2.0)),
        power_points_dbm=tuple(powers if powers is not None else (0.0,)),
    )


def _create(store, stage, *, calibration=False, grid=None, run_id=RUN_ID):
    stage_task_id = build_stage_task_id(run_id, stage)
    documents = [_config_document(stage_task_id)]
    if calibration:
        documents.append(_calibration_document(stage_task_id))
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=grid if grid is not None else _grid(stage_task_id, stage),
            created_at=CREATED_AT,
            frozen_documents=tuple(documents),
        )
    )
    return stage_task_id


def _insert_test_publish_intent(connection, stage_task_id, status="pending"):
    run_id, stage = stage_task_id.rsplit(":", 1)
    measurement_type, schema_version = {
        "cable_loss": ("cable_loss", "1.0"),
        "driver_mapping": ("driver_power_mapping", "2.0"),
        "amplifier": ("amplifier", "1.0"),
    }[stage]
    has_plan = status in ("pending", "registered")
    measurement_id = f"{stage}_" + "a" * 32
    operation_id = "test-intent"
    connection.execute(
        """
        INSERT INTO publish_intents (
            stage_task_id, run_id, measurement_type, stage, created_at,
            schema_version, formal_status, operation_id, status, updated_at,
            measurement_id, result_path, staging_path, planned_sha256, size_bytes,
            source_rounds, source_rounds_digest, points_digest, reason
        ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            stage_task_id, run_id, measurement_type, stage, CREATED_AT,
            schema_version, operation_id, status, CREATED_AT,
            measurement_id if has_plan else None,
            f"test_results/{stage}/{measurement_id}.json" if has_plan else None,
            f"test_results/{stage}/.resume_staging/{measurement_id}.{operation_id}.tmp.json" if has_plan else None,
            "a" * 64 if has_plan else None, 1 if has_plan else None,
            "{}" if has_plan else None, "b" * 64 if has_plan else None,
            "c" * 64 if has_plan else None,
            "test_conflict" if status == "unresolved" else None,
        ),
    )


def _point(
    stage_task_id,
    stage,
    *,
    scan_round=1,
    frequency=1.0,
    values=None,
    path="path1",
    target_input_dbm=-10.0,
    power_dbm=0.0,
):
    if stage == "cable_loss":
        identity = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="cable_loss",
            scan_round=scan_round,
            frequency_ghz=frequency,
            path=path,
        )
    elif stage == "driver_mapping":
        identity = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="driver_power_mapping",
            scan_round=scan_round,
            frequency_ghz=frequency,
            target_input_dbm=target_input_dbm,
        )
    else:
        identity = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="amplifier",
            scan_round=scan_round,
            frequency_ghz=frequency,
            power_dbm=power_dbm,
        )
    if stage == "driver_mapping":
        driver_source = target_input_dbm - 1.0
        default_values = {
            "target_input_power_dbm": target_input_dbm,
            "source_power_dbm": driver_source,
            "driver_output_power_dbm": target_input_dbm,
            "gain_db": target_input_dbm - driver_source,
        }
    elif stage == "amplifier":
        default_values = {
            "target_input_power_dbm": float(power_dbm),
            "input_power_dut_dbm": float(power_dbm),
            "output_power_dut_dbm": float(power_dbm) + 20.0,
            "gain_db": 20.0,
        }
    else:
        default_values = {"raw": 0.25}
    return CommittedPoint(
        point=identity,
        values=default_values if values is None else values,
        valid=True,
        complete=True,
    )


def _raw_point(
    stage_task_id,
    *,
    scan_round=1,
    frequency=1.0,
    source_power_dbm=-3.0,
    values=None,
    valid=True,
    complete=True,
):
    identity = LogicalPointIdentity(
        stage_task_id=stage_task_id,
        measurement_type="driver_power_mapping",
        scan_round=scan_round,
        frequency_ghz=frequency,
        kind=POINT_KIND_DRIVER_RAW,
        source_power_dbm=source_power_dbm,
    )
    raw_output = source_power_dbm + 1.0
    default_values = {
        "source_power_dbm": source_power_dbm,
        "driver_output_power_dbm": raw_output,
        "gain_db": raw_output - source_power_dbm,
        "analyzer_raw_dbm": raw_output - 10.0,
    }
    return CommittedPoint(
        point=identity,
        values=default_values if values is None else values,
        valid=valid,
        complete=complete,
    )


def _markers(stage_task_id, stage, *, scan_round=1, frequency=1.0):
    if stage == "cable_loss":
        return CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=scan_round,
            completed_paths=("path1",),
            completed_path_frequencies=(("path1", frequency),),
        )
    if stage == "driver_mapping":
        return CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=scan_round,
            completed_frequencies=(frequency,),
            completed_target_points=((frequency, -10.0),),
        )
    return CompletionMarkers(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        completed_frequencies=(frequency,),
    )


def _round(stage_task_id, *, scan_round=1, ended=True):
    return ScanRound(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        status=ScanRoundStatus.COMPLETED if ended else ScanRoundStatus.IN_PROGRESS,
        started_at=ROUND_STARTED,
        ended_at=ROUND_ENDED if ended else None,
    )


def _commit(
    store,
    stage_task_id,
    stage,
    *,
    scan_round=1,
    frequency=1.0,
    point=None,
    ended=True,
):
    return store.commit_point(
        stage_task_id,
        point if point is not None else _point(stage_task_id, stage, scan_round=scan_round, frequency=frequency),
        markers=_markers(stage_task_id, stage, scan_round=scan_round, frequency=frequency),
        scan_round=_round(stage_task_id, scan_round=scan_round, ended=ended),
    )


def _full_markers(grid, *, scan_round=1):
    if grid.stage == "cable_loss":
        pairs = tuple(
            (path, frequency)
            for path in grid.paths
            for frequency in grid.frequencies
        )
        return CompletionMarkers(
            stage_task_id=grid.stage_task_id,
            scan_round=scan_round,
            completed_path_frequencies=pairs,
        )
    if grid.stage == "driver_mapping":
        pairs = tuple(
            (frequency, target)
            for frequency in grid.frequencies
            for target in grid.target_inputs_dbm
        )
        return CompletionMarkers(
            stage_task_id=grid.stage_task_id,
            scan_round=scan_round,
            completed_frequencies=grid.frequencies,
            completed_target_points=pairs,
        )
    return CompletionMarkers(
        stage_task_id=grid.stage_task_id,
        scan_round=scan_round,
        completed_frequencies=grid.frequencies,
    )


def _commit_full_grid(store, stage_task_id, stage, grid, *, scan_round=1, ended=True):
    markers = _full_markers(grid, scan_round=scan_round)
    round_value = _round(stage_task_id, scan_round=scan_round, ended=ended)
    commit_round = _round(stage_task_id, scan_round=scan_round, ended=False)
    result = None
    if stage == "driver_mapping":
        for frequency in grid.frequencies:
            result = _commit_driver_round_frequency(
                store,
                stage_task_id,
                grid,
                scan_round=scan_round,
                round_value=commit_round,
                frequency=frequency,
                markers=markers,
            )
        if ended:
            store.save_scan_round(stage_task_id, round_value)
        return result
    if stage == "cable_loss":
        coordinates = (
            {"path": path, "frequency": frequency}
            for path in grid.paths
            for frequency in grid.frequencies
        )
    elif stage == "driver_mapping":
        coordinates = (
            {"frequency": frequency, "target_input_dbm": target}
            for frequency in grid.frequencies
            for target in grid.target_inputs_dbm
        )
    else:
        coordinates = (
            {"frequency": frequency, "power_dbm": power}
            for frequency in grid.frequencies
            for power in grid.power_points_dbm
        )
    for coordinate in coordinates:
        result = store.commit_point(
            stage_task_id,
            _point(
                stage_task_id,
                stage,
                scan_round=scan_round,
                **coordinate,
            ),
            markers=markers,
            scan_round=commit_round,
        )
    if ended:
        store.save_scan_round(stage_task_id, round_value)
    return result


def _commit_driver_round_frequency(
    store,
    stage_task_id,
    grid,
    *,
    scan_round,
    round_value,
    frequency,
    markers,
    include_raw=True,
    include_targets=True,
    targets=None,
):
    result = None
    commit_round = _round(
        stage_task_id,
        scan_round=scan_round,
        ended=False,
    )
    target_values = tuple(
        grid.target_inputs_dbm if targets is None else targets
    )
    if include_raw:
        for target in target_values:
            result = store.commit_point(
                stage_task_id,
                _raw_point(
                    stage_task_id,
                    scan_round=scan_round,
                    frequency=frequency,
                    source_power_dbm=target - 1.0,
                ),
                markers=markers,
                scan_round=commit_round,
            )
    if include_targets:
        for target in target_values:
            result = store.commit_point(
                stage_task_id,
                _point(
                    stage_task_id,
                    "driver_mapping",
                    scan_round=scan_round,
                    frequency=frequency,
                    target_input_dbm=target,
                ),
                markers=markers,
                scan_round=commit_round,
            )
    if (
        round_value.status is not ScanRoundStatus.IN_PROGRESS
        and (
            frequency == max(grid.frequencies)
            or markers.completed_frequencies == (frequency,)
        )
    ):
        store.save_scan_round(stage_task_id, round_value)
    return result


@contextmanager
def _connect(path):
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def _stage_snapshot(path, stage_task_id):
    """直接读取目标阶段任务全部任务级行，用于逐字段隔离对照。"""
    with _connect(path) as connection:
        snapshot = {}
        for table in (
            "stage_tasks",
            "points",
            "progress_snapshots",
            "completion_markers",
            "scan_rounds",
            "frozen_documents",
            "attempts",
            "interruptions",
            "recoveries",
            "protection_states",
            "delivery_states",
            "publish_intents",
        ):
            rows = connection.execute(
                f"SELECT * FROM {table} WHERE stage_task_id = ?", (stage_task_id,)
            ).fetchall()
            snapshot[table] = tuple(
                {key: row[key] for key in row.keys()} for row in rows
            )
        return snapshot


def _full_facts():
    return DeliveryFacts(
        valid_points_complete=True,
        grid_complete=True,
        complete_valid_round_exists=True,
        protection_cleared=True,
        publish_eligibility_passed=True,
        formal_result_registered=True,
        csv_completed=True,
        report_completed=True,
        artifact_files_verified=True,
    )


class _FakeRunRepository:
    def __init__(self, config, hardware):
        self.config = config
        self.hardware = hardware

    def read_config(self, run_id, *, verify=True):
        return self.config

    def read_run_json(self, run_id, relative_path, *, verify=True):
        return self.hardware


class ResumeStoreLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.database = Path(self._directory.name) / "resume.sqlite3"
        self.store = _store(self._directory.name)

    def tearDown(self):
        self._directory.cleanup()

    def test_write_transaction_wraps_sqlite_driver_errors(self):
        with patch.object(
            self.store,
            "_require_current_schema_version",
            side_effect=sqlite3.OperationalError("injected write I/O failure"),
        ):
            with self.assertRaises(ResumeStoreError) as caught:
                with self.store._transaction():
                    self.fail("transaction must reject before yielding")
        self.assertEqual(caught.exception.reason_code, "store_write_error")
        self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)

    def test_create_initializes_measuring_and_freezes_three_stage_metadata(self):
        stage_task_ids = {}
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            stage_task_ids[stage] = _create(
                self.store, stage, calibration=(stage == "cable_loss")
            )
        summaries = self.store.list_tasks()
        self.assertEqual(len(summaries), 3)
        for stage, stage_task_id in stage_task_ids.items():
            with self.subTest(stage=stage):
                summary = self.store.read_summary(stage_task_id)
                self.assertEqual(summary.stage_task_id, stage_task_id)
                self.assertEqual(summary.run_id, RUN_ID)
                self.assertEqual(summary.stage, stage)
                self.assertIs(summary.delivery_status, TaskDeliveryStatus.MEASURING)
                self.assertEqual(summary.created_at, CREATED_AT)
                self.assertEqual(summary.progress.committed_valid_points, 0)
        with _connect(self.database) as connection:
            rows = connection.execute(
                "SELECT stage, measurement_type, formal_result_schema_version, "
                "formal_result_status, delivery_status FROM stage_tasks "
                "ORDER BY stage"
            ).fetchall()
            delivery_rows = connection.execute(
                "SELECT stage_task_id, delivery_status FROM delivery_states "
                "ORDER BY stage_task_id"
            ).fetchall()
        self.assertEqual(len(delivery_rows), 3)
        self.assertEqual(
            {row["delivery_status"] for row in delivery_rows}, {"MEASURING"}
        )
        self.assertEqual(
            {row["stage_task_id"] for row in delivery_rows}, set(stage_task_ids.values())
        )
        self.assertEqual(
            [(row["formal_result_status"], row["delivery_status"]) for row in rows],
            [("completed", "MEASURING")] * 3,
        )
        self.assertEqual(
            {row["measurement_type"] for row in rows},
            {"cable_loss", "driver_power_mapping", "amplifier"},
        )
        self.assertEqual(
            {
                (row["measurement_type"], row["formal_result_schema_version"])
                for row in rows
            },
            {("cable_loss", "1.0"), ("driver_power_mapping", "2.0"), ("amplifier", "1.0")},
        )

    def test_commit_point_is_visible_with_progress_markers_and_round_atomically(self):
        stage_task_id = _create(self.store, "cable_loss")
        result = _commit(self.store, stage_task_id, "cable_loss")
        self.assertIsInstance(result, PointCommitResult)
        self.assertTrue(result.accepted)
        self.assertFalse(result.idempotent_duplicate)
        self.assertEqual(result.progress.committed_valid_points, 1)
        self.assertEqual(result.last_committed.valid_points, 1)
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertTrue(progress.markers.is_path_completed("path1"))
        detail = self.store.load_task(stage_task_id)
        self.assertEqual(len(detail.points), 1)
        self.assertEqual(len(detail.rounds), 1)
        selected = self.store.read_formal_result_round(stage_task_id)
        self.assertEqual(selected.scan_round, 1)
        self.assertEqual(detail.points[0].values["raw"], 0.25)

    def test_marker_failure_rolls_back_point_progress_and_round(self):
        stage_task_id = _create(self.store, "amplifier")
        before = _stage_snapshot(self.database, stage_task_id)
        with patch.object(
            self.store, "_upsert_markers", side_effect=RuntimeError("模拟标记写失败")
        ):
            with self.assertRaises(RuntimeError):
                _commit(self.store, stage_task_id, "amplifier")
        after = _stage_snapshot(self.database, stage_task_id)
        self.assertEqual(before, after)
        self.assertEqual(self.store.read_progress(stage_task_id).committed_valid_points, 0)

    def test_progress_write_failure_keeps_last_successful_position(self):
        stage_task_id = _create(self.store, "driver_mapping")
        first = _commit(
            self.store,
            stage_task_id,
            "driver_mapping",
            frequency=1.0,
            ended=False,
        )
        snapshot = _stage_snapshot(self.database, stage_task_id)
        with patch.object(
            self.store, "_write_progress", side_effect=RuntimeError("模拟进度写失败")
        ):
            with self.assertRaises(RuntimeError):
                _commit(
                    self.store,
                    stage_task_id,
                    "driver_mapping",
                    frequency=2.0,
                    ended=False,
                )
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), snapshot)
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(progress.last_committed.point.frequency_ghz, 1.0)
        self.assertEqual(progress.last_committed, first.last_committed)

    def test_retry_same_logical_point_is_idempotent_per_round(self):
        stage_task_id = _create(self.store, "amplifier")
        first = _commit(self.store, stage_task_id, "amplifier")
        second = _commit(self.store, stage_task_id, "amplifier")
        self.assertFalse(second.accepted)
        self.assertTrue(second.idempotent_duplicate)
        self.assertEqual(second.progress.committed_valid_points, 1)
        third = _commit(
            self.store, stage_task_id, "amplifier", scan_round=2
        )
        self.assertTrue(third.accepted)
        self.assertEqual(third.progress.scan_round, 2)
        self.assertEqual(third.progress.committed_valid_points, 1)
        detail = self.store.load_task(stage_task_id)
        self.assertEqual(len(detail.points), 2)
        self.assertEqual({item.point.scan_round for item in detail.points}, {1, 2})

    def test_out_of_grid_point_is_rejected_without_advancing_progress(self):
        stage_task_id = _create(self.store, "cable_loss")
        before = _stage_snapshot(self.database, stage_task_id)
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                stage_task_id,
                _point(stage_task_id, "cable_loss", frequency=9.0),
                markers=_markers(stage_task_id, "cable_loss", frequency=9.0),
                scan_round=_round(stage_task_id),
            )
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        self.assertEqual(
            self.store.read_progress(stage_task_id).committed_valid_points, 0
        )

    def test_invalid_or_incomplete_point_is_stored_but_not_counted(self):
        stage_task_id = _create(self.store, "cable_loss")
        invalid = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=stage_task_id,
                measurement_type="cable_loss",
                scan_round=1,
                frequency_ghz=1.0,
                path="path1",
            ),
            values={"raw": None},
            valid=False,
            complete=True,
        )
        result = _commit(self.store, stage_task_id, "cable_loss", point=invalid)
        self.assertTrue(result.accepted)
        self.assertEqual(result.progress.committed_valid_points, 0)
        self.assertIsNone(result.last_committed.point)
        self.assertEqual(len(self.store.load_task(stage_task_id).points), 1)

    def test_counted_point_requires_non_empty_measured_values(self):
        stage_task_id = _create(self.store, "cable_loss")
        first = _commit(self.store, stage_task_id, "cable_loss", frequency=1.0)
        before = _stage_snapshot(self.database, stage_task_id)
        empty_variants = ({}, {"raw": None}, {"raw": None, "loss_db": None})
        for values in empty_variants:
            with self.subTest(values=values):
                identity = _point(
                    stage_task_id, "cable_loss", frequency=2.0
                ).point
                with self.assertRaises(ResumeStoreError):
                    _commit(
                        self.store,
                        stage_task_id,
                        "cable_loss",
                        frequency=2.0,
                        point=CommittedPoint(
                            point=identity,
                            values=values,
                            valid=True,
                            complete=True,
                        ),
                    )
                self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(progress.last_committed, first.last_committed)
        self.assertEqual(len(self.store.load_task(stage_task_id).points), 1)

    def test_zero_valued_point_is_counted(self):
        stage_task_id = _create(self.store, "amplifier")
        identity = _point(stage_task_id, "amplifier").point
        result = self.store.commit_point(
            stage_task_id,
            CommittedPoint(
                point=identity,
                values={"raw": 0.0, "aux": None},
                valid=True,
                complete=True,
            ),
            markers=_markers(stage_task_id, "amplifier"),
            scan_round=_round(stage_task_id),
        )
        self.assertTrue(result.accepted)
        self.assertEqual(result.progress.committed_valid_points, 1)
        self.assertEqual(result.progress.last_committed.point.frequency_ghz, 1.0)

    def test_driver_raw_probes_are_stored_without_target_progress(self):
        stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
        grid = _grid(
            stage_task_id,
            "driver_mapping",
            frequencies=(1.0, 2.0),
            targets=(-10.0,),
        )
        _create(self.store, "driver_mapping", grid=grid)
        markers = _full_markers(grid)
        round_value = _round(stage_task_id, ended=False)
        results = []
        for frequency, source in (
            (1.0, -3.0),
            (1.0, -4.0),
            (1.0, -5.0),
            (2.0, -3.0),
        ):
            results.append(
                self.store.commit_point(
                    stage_task_id,
                    _raw_point(
                        stage_task_id,
                        frequency=frequency,
                        source_power_dbm=source,
                    ),
                    markers=markers,
                    scan_round=round_value,
                )
            )
        retry = self.store.commit_point(
            stage_task_id,
            _raw_point(stage_task_id, frequency=1.0, source_power_dbm=-3.0),
            markers=markers,
            scan_round=round_value,
        )
        progress = self.store.read_progress(stage_task_id)
        self.assertTrue(all(item.accepted for item in results))
        self.assertTrue(retry.idempotent_duplicate)
        self.assertEqual(progress.planned_points_total, 2)
        self.assertEqual(progress.committed_valid_points, 0)
        self.assertFalse(progress.all_planned_points_valid)
        self.assertIsNotNone(progress.last_committed)
        self.assertEqual(progress.last_committed.point.kind, POINT_KIND_DRIVER_RAW)
        self.assertEqual(progress.last_committed.point.source_power_dbm, -3.0)
        self.assertEqual(progress.last_committed.valid_points, 0)
        self.assertEqual(progress.valid_frequencies, ())
        detail = self.store.load_task(stage_task_id)
        raw_points = [item for item in detail.points if item.point.kind == POINT_KIND_DRIVER_RAW]
        self.assertEqual(len(raw_points), 4)
        self.assertEqual(
            {
                (item.point.frequency_ghz, item.point.source_power_dbm)
                for item in raw_points
            },
            {(1.0, -3.0), (1.0, -4.0), (1.0, -5.0), (2.0, -3.0)},
        )
        reopened = _store(self._directory.name)
        reopened_progress = reopened.read_progress(stage_task_id)
        reopened_detail = reopened.load_task(stage_task_id)
        self.assertEqual(reopened_progress.last_committed, progress.last_committed)
        self.assertEqual(
            {
                (item.point.kind, item.point.source_power_dbm)
                for item in reopened_detail.points
                if item.point.kind == POINT_KIND_DRIVER_RAW
            },
            {
                (POINT_KIND_DRIVER_RAW, -3.0),
                (POINT_KIND_DRIVER_RAW, -4.0),
                (POINT_KIND_DRIVER_RAW, -5.0),
            },
        )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")

    def test_raw_and_target_same_frequency_coexist_but_raw_outside_grid_rejected(self):
        stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
        grid = _grid(
            stage_task_id,
            "driver_mapping",
            frequencies=(1.0, 2.0),
            targets=(-10.0,),
        )
        _create(self.store, "driver_mapping", grid=grid)
        markers = _full_markers(grid)
        round_value = _round(stage_task_id, ended=False)
        self.store.commit_point(
            stage_task_id,
            _raw_point(stage_task_id, frequency=1.0, source_power_dbm=-10.0),
            markers=markers,
            scan_round=round_value,
        )
        self.store.commit_point(
            stage_task_id,
            _point(stage_task_id, "driver_mapping", frequency=1.0),
            markers=markers,
            scan_round=round_value,
        )
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 1)
        kinds = {
            item.point.kind for item in self.store.load_task(stage_task_id).points
        }
        self.assertEqual(kinds, {POINT_KIND_DRIVER_RAW, POINT_KIND_TARGET})
        before = _stage_snapshot(self.database, stage_task_id)
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                stage_task_id,
                _raw_point(stage_task_id, frequency=9.0, source_power_dbm=-3.0),
                markers=markers,
                scan_round=round_value,
            )
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                stage_task_id,
                _raw_point(
                    build_stage_task_id("20261223T020304Z_beef5678", "driver_mapping"),
                    frequency=1.0,
                    source_power_dbm=-3.0,
                ),
                markers=markers,
                scan_round=round_value,
            )
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                stage_task_id,
                _raw_point(
                    stage_task_id,
                    frequency=2.0,
                    source_power_dbm=-3.0,
                    values={},
                ),
                markers=markers,
                scan_round=round_value,
            )
        self.assertEqual(
            self.store.read_progress(stage_task_id).committed_valid_points, 1
        )

    def test_invalid_point_retry_may_upgrade_once_without_double_count(self):
        stage_task_id = _create(self.store, "cable_loss")
        invalid = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=stage_task_id,
                measurement_type="cable_loss",
                scan_round=1,
                frequency_ghz=1.0,
                path="path1",
            ),
            values={"raw": None},
            valid=False,
            complete=True,
        )
        _commit(self.store, stage_task_id, "cable_loss", point=invalid)
        upgraded = _commit(
            self.store,
            stage_task_id,
            "cable_loss",
            point=CommittedPoint(
                point=invalid.point,
                values={"raw": 0.75},
                valid=True,
                complete=True,
            ),
        )
        self.assertTrue(upgraded.accepted)
        self.assertFalse(upgraded.idempotent_duplicate)
        self.assertEqual(upgraded.progress.committed_valid_points, 1)
        duplicate = _commit(
            self.store,
            stage_task_id,
            "cable_loss",
            point=CommittedPoint(
                point=invalid.point,
                values={"raw": 0.75},
                valid=True,
                complete=True,
            ),
        )
        self.assertFalse(duplicate.accepted)
        self.assertTrue(duplicate.idempotent_duplicate)
        self.assertEqual(duplicate.progress.committed_valid_points, 1)

    def test_commit_and_rollback_never_touch_other_stage_rows(self):
        cable = _create(self.store, "cable_loss")
        driver = _create(self.store, "driver_mapping")
        amplifier = _create(self.store, "amplifier")
        driver_before = _stage_snapshot(self.database, driver)
        amplifier_before = _stage_snapshot(self.database, amplifier)
        _commit(self.store, cable, "cable_loss")
        self.assertEqual(_stage_snapshot(self.database, driver), driver_before)
        self.assertEqual(_stage_snapshot(self.database, amplifier), amplifier_before)
        with patch.object(
            self.store, "_write_progress", side_effect=RuntimeError("模拟失败")
        ):
            with self.assertRaises(RuntimeError):
                _commit(self.store, cable, "cable_loss", frequency=2.0)
        self.assertEqual(_stage_snapshot(self.database, driver), driver_before)
        self.assertEqual(_stage_snapshot(self.database, amplifier), amplifier_before)

    def test_reopen_preserves_fixed_metadata_created_at_and_rebuildable_values(self):
        stage_task_id = _create(self.store, "cable_loss")
        _commit(self.store, stage_task_id, "cable_loss", frequency=1.0, point=CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=stage_task_id,
                measurement_type="cable_loss",
                scan_round=1,
                frequency_ghz=1.0,
                path="path1",
            ),
            values={"cable1": 1.25},
            valid=True,
            complete=True,
        ))
        original = self.store.read_summary(stage_task_id)
        reopened = _store(self._directory.name, journal_mode="WAL")
        summary = reopened.read_summary(stage_task_id)
        self.assertEqual(summary, original)
        detail = reopened.load_task(stage_task_id)
        rebuilt = {
            item.point.frequency_ghz: item.values["cable1"] for item in detail.points
        }
        self.assertEqual(rebuilt, {1.0: 1.25})
        with _connect(self.database) as connection:
            row = connection.execute(
                "SELECT run_id, stage, created_at, measurement_type, "
                "formal_result_schema_version, formal_result_status "
                "FROM stage_tasks WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchone()
        self.assertEqual(
            tuple(row),
            (
                RUN_ID,
                "cable_loss",
                CREATED_AT,
                "cable_loss",
                "1.0",
                "completed",
            ),
        )

    def test_reopen_keeps_frozen_grid_and_planned_total(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        _commit(self.store, stage_task_id, "cable_loss")
        reopened = _store(self._directory.name)
        progress = reopened.read_progress(stage_task_id)
        self.assertEqual(progress.planned_points_total, 6)
        with _connect(self.database) as connection:
            row = connection.execute(
                "SELECT planned_frequencies_json, planned_paths_json, "
                "planned_target_inputs_json, planned_power_points_json, "
                "planned_points_total FROM stage_tasks WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchone()
        self.assertEqual(
            tuple(row),
            ('[1.0,2.0,3.0]', '["path1","path2"]', "[]", "[]", 6),
        )

    def test_all_stage_type_values_are_rebuildable_from_points_after_reopen(self):
        cable = _create(self.store, "cable_loss")
        driver = _create(self.store, "driver_mapping")
        amplifier = _create(self.store, "amplifier")
        cases = (
            (cable, "cable_loss", {"loss_db": 1.25}),
            (
                driver,
                "driver_mapping",
                {
                    "target_input_power_dbm": -10.0,
                    "source_power_dbm": -11.0,
                    "driver_output_power_dbm": -10.0,
                    "gain_db": 1.0,
                },
            ),
            (amplifier, "amplifier", {"results": [{"power_dbm": 0.0, "gain_db": 12.5}]}),
        )
        for stage_task_id, stage, values in cases:
            _commit(
                self.store,
                stage_task_id,
                stage,
                point=CommittedPoint(
                    point=_point(stage_task_id, stage).point,
                    values=values,
                    valid=True,
                    complete=True,
                ),
            )
        reopened = _store(self._directory.name)
        for stage_task_id, stage, values in cases:
            detail = reopened.load_task(stage_task_id)
            self.assertEqual(detail.points[0].values, values, stage)

    def test_frozen_calibration_body_survives_source_change_and_deletion(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "calibration.json"
            source.write_bytes(b'{"cable1": 2.0}')
            document = read_frozen_document_from_file(
                stage_task_id,
                FrozenDocumentKind.CALIBRATION,
                source,
                schema_version="1.0",
            )
            store = _store(self._directory.name)
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(RUN_ID, "cable_loss"),
                    grid=_grid(stage_task_id, "cable_loss"),
                    created_at=CREATED_AT,
                    frozen_documents=(
                        _config_document(stage_task_id),
                        document,
                    ),
                )
            )
            expected_bytes = document.body
            expected_digest = document.sha256
            source.write_bytes(b'{"cable1": 999.0}')
            source.unlink()
            restored = store.read_frozen_document(
                stage_task_id, FrozenDocumentKind.CALIBRATION
            )
            self.assertEqual(restored.body, expected_bytes)
            self.assertEqual(restored.sha256, expected_digest)
            self.assertEqual(restored.source_path, document.source_path)
            reopened = _store(self._directory.name)
            restored_after_reopen = reopened.read_frozen_document(
                stage_task_id, FrozenDocumentKind.CALIBRATION
            )
            self.assertEqual(restored_after_reopen.body, expected_bytes)
            self.assertEqual(restored_after_reopen.sha256, expected_digest)

    def test_target_corruption_blocks_only_target_stage_writes(self):
        cable = _create(self.store, "cable_loss", calibration=True)
        with _connect(self.database) as connection:
            row = connection.execute(
                "SELECT body FROM frozen_documents WHERE stage_task_id = ? "
                "AND kind = 'calibration'",
                (cable,),
            ).fetchone()
            original = bytes(row["body"])
            tampered = b'{"cable1": 9.0}'
            self.assertEqual(len(tampered), len(original))
            connection.execute(
                "UPDATE frozen_documents SET body = ? WHERE stage_task_id = ? "
                "AND kind = 'calibration'",
                (tampered, cable),
            )
        driver = _create(self.store, "driver_mapping")
        _commit(self.store, driver, "driver_mapping")
        self.assertEqual(
            self.store.read_progress(driver).committed_valid_points, 1
        )
        self.assertEqual(len(self.store.list_tasks()), 2)
        with self.assertRaises(ResumeStoreCorruptionError):
            _commit(self.store, cable, "cable_loss")
        with self.assertRaises(ResumeStoreCorruptionError):
            self.store.verify_integrity()

    def test_tampered_frozen_body_keeps_reads_but_rejects_writes(self):
        stage_task_id = _create(self.store, "cable_loss", calibration=True)
        with _connect(self.database) as connection:
            row = connection.execute(
                "SELECT body FROM frozen_documents WHERE stage_task_id = ? "
                "AND kind = 'calibration'",
                (stage_task_id,),
            ).fetchone()
            original = bytes(row["body"])
            tampered = b'{"cable1": 9.0}'
            self.assertEqual(len(tampered), len(original))
            connection.execute(
                "UPDATE frozen_documents SET body = ? WHERE stage_task_id = ? "
                "AND kind = 'calibration'",
                (tampered, stage_task_id),
            )
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertEqual(self.store.read_summary(stage_task_id).stage, "cable_loss")
        with self.assertRaises(ResumeStoreCorruptionError):
            self.store.read_frozen_document(stage_task_id, FrozenDocumentKind.CALIBRATION)
        with self.assertRaises(ResumeStoreCorruptionError):
            self.store.verify_integrity()
        with self.assertRaises(ResumeStoreCorruptionError):
            _commit(self.store, stage_task_id, "cable_loss")
        with self.assertRaises(ResumeStoreCorruptionError):
            self.store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=stage_task_id,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            )

    def test_created_at_is_validated_by_schema_and_domain(self):
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        with self.assertRaises(ResumeContractError):
            self.store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(RUN_ID, "amplifier"),
                    grid=_grid(stage_task_id, "amplifier"),
                    created_at="2026-12-23 01:02:03",
                    frozen_documents=(_config_document(stage_task_id),),
                )
            )
        self.assertEqual(self.store.list_tasks(), ())


class ResumeStoreDeliveryTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.database = Path(self._directory.name) / "resume.sqlite3"
        self.store = _store(self._directory.name)

    def tearDown(self):
        self._directory.cleanup()

    def _publish(self, stage_task_id, stage):
        _commit_full_grid(
            self.store,
            stage_task_id,
            stage,
            _grid(stage_task_id, stage),
        )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        return decision

    def _pending_delivery(self, stage_task_id, stage):
        self._publish(stage_task_id, stage)
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        return decision

    def _rewrite_round_values(self, stage_task_id, payload, *, scan_round=1):
        with _connect(self.database) as connection:
            connection.execute(
                "UPDATE points SET values_json = ? "
                "WHERE stage_task_id = ? AND scan_round = ?",
                (payload, stage_task_id, scan_round),
            )

    def test_full_grid_empty_values_with_all_facts_cannot_publish(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        for path in grid.paths:
            for frequency in grid.frequencies:
                identity = _point(
                    stage_task_id, "cable_loss", frequency=frequency, path=path
                ).point
                with self.subTest(path=path, frequency=frequency):
                    with self.assertRaises(ResumeStoreError):
                        self.store.commit_point(
                            stage_task_id,
                            CommittedPoint(
                                point=identity,
                                values={},
                                valid=True,
                                complete=True,
                            ),
                            markers=_full_markers(grid),
                            scan_round=_round(stage_task_id),
                        )
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.planned_points_total, 6)
        self.assertEqual(progress.committed_valid_points, 0)
        self.assertFalse(progress.all_planned_points_valid)
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_full_grid_null_only_values_with_all_facts_cannot_publish(self):
        for values in ({"raw": None}, {"loss_db": None, "aux": None}):
            with self.subTest(values=values), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
                grid = _grid(
                    stage_task_id,
                    "cable_loss",
                    frequencies=(1.0, 2.0, 3.0),
                    paths=("path1", "path2"),
                )
                _create(store, "cable_loss", grid=grid)
                for path in grid.paths:
                    for frequency in grid.frequencies:
                        identity = _point(
                            stage_task_id, "cable_loss", frequency=frequency, path=path
                        ).point
                        with self.subTest(path=path, frequency=frequency):
                            with self.assertRaises(ResumeStoreError):
                                store.commit_point(
                                    stage_task_id,
                                    CommittedPoint(
                                        point=identity,
                                        values=dict(values),
                                        valid=True,
                                        complete=True,
                                    ),
                                    markers=_full_markers(grid),
                                    scan_round=_round(stage_task_id),
                                )
                progress = store.read_progress(stage_task_id)
                self.assertEqual(progress.planned_points_total, 6)
                self.assertEqual(progress.committed_valid_points, 0)
                self.assertFalse(progress.all_planned_points_valid)
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason_code, "persisted_measurement_incomplete"
                )
                self.assertIs(
                    store.read_summary(stage_task_id).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )

    def test_persisted_counted_rows_without_values_body_cannot_publish_after_reopen(
        self,
    ):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        _commit_full_grid(self.store, stage_task_id, "cable_loss", grid)
        last = self.store.read_progress(stage_task_id).last_committed
        self.assertIsNotNone(last)
        for payload in ("{}", '{"raw": null}', "null", "[]", "{bad"):
            with self.subTest(payload=payload):
                self._rewrite_round_values(stage_task_id, payload)
                reopened = _store(self._directory.name)
                progress = reopened.read_progress(stage_task_id)
                self.assertEqual(progress.committed_valid_points, 6)
                self.assertTrue(progress.all_planned_points_valid)
                decision = reopened.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason_code, "persisted_measurement_incomplete"
                )
                self.assertIs(
                    reopened.read_summary(stage_task_id).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )
                self.assertEqual(
                    reopened.read_progress(stage_task_id).last_committed, last
                )

    def test_partial_missing_values_body_in_counted_round_is_rejected_by_guard(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        _commit_full_grid(self.store, stage_task_id, "cable_loss", grid)
        last = self.store.read_progress(stage_task_id).last_committed
        self.assertIsNotNone(last)
        with _connect(self.database) as connection:
            connection.execute(
                "UPDATE points SET values_json = ? WHERE stage_task_id = ? "
                "AND scan_round = 1 AND path_key = 'path2' AND frequency_ghz = 3.0",
                ("{}", stage_task_id),
            )
        reopened = _store(self._directory.name)
        progress = reopened.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 6)
        self.assertTrue(progress.all_planned_points_valid)
        self.assertEqual(progress.last_committed, last)
        decision = reopened.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")
        self.assertIs(
            reopened.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_full_grid_with_zero_valued_points_can_publish(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        markers = _full_markers(grid)
        round_value = _round(stage_task_id, ended=False)
        for path in grid.paths:
            for frequency in grid.frequencies:
                identity = _point(
                    stage_task_id, "cable_loss", frequency=frequency, path=path
                ).point
                result = self.store.commit_point(
                    stage_task_id,
                    CommittedPoint(
                        point=identity,
                        values={"loss_db": 0.0, "aux": None},
                        valid=True,
                        complete=True,
                    ),
                    markers=markers,
                    scan_round=round_value,
                )
                self.assertTrue(result.accepted)
        self.store.save_scan_round(stage_task_id, _round(stage_task_id))
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 6)
        self.assertTrue(progress.all_planned_points_valid)
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_premature_publish_is_rejected_with_status_unchanged(self):
        stage_task_id = _create(self.store, "cable_loss")
        rejected = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=DeliveryFacts(),
            )
        )
        self.assertFalse(rejected.allowed)
        self.assertEqual(rejected.reason_code, "measurement_not_complete")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        claimed = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(claimed.allowed)
        self.assertEqual(claimed.reason_code, "persisted_measurement_incomplete")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_partial_six_point_grid_with_all_facts_cannot_publish(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        self.store.commit_point(
            stage_task_id,
            _point(stage_task_id, "cable_loss", frequency=1.0, path="path1"),
            markers=_full_markers(grid),
            scan_round=_round(stage_task_id),
        )
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.planned_points_total, 6)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertFalse(progress.all_planned_points_valid, "1/6 不得报告全部计划点有效")
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_old_completed_round_with_current_in_progress_is_rejected(self):
        stage_task_id = _create(self.store, "driver_mapping")
        grid = _grid(stage_task_id, "driver_mapping")
        _commit_full_grid(self.store, stage_task_id, "driver_mapping", grid)
        _commit_full_grid(
            self.store,
            stage_task_id,
            "driver_mapping",
            grid,
            scan_round=2,
            ended=False,
        )
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.scan_round, 2)
        self.assertTrue(
            progress.all_planned_points_valid,
            "当前轮数据完整时仍须因轮次未完成而拒绝发布",
        )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_multiple_completed_rounds_are_rejected(self):
        stage_task_id = _create(self.store, "cable_loss")
        grid = _grid(stage_task_id, "cable_loss")
        _commit_full_grid(self.store, stage_task_id, "cable_loss", grid)
        _commit_full_grid(
            self.store, stage_task_id, "cable_loss", grid, scan_round=2
        )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_full_current_grid_with_unique_round_can_publish(self):
        stage_task_id = build_stage_task_id(RUN_ID, "cable_loss")
        grid = _grid(
            stage_task_id,
            "cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        _create(self.store, "cable_loss", grid=grid)
        _commit_full_grid(self.store, stage_task_id, "cable_loss", grid)
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.planned_points_total, 6)
        self.assertEqual(progress.committed_valid_points, 6)
        self.assertTrue(progress.all_planned_points_valid)
        self.assertEqual(
            self.store.read_formal_result_round(stage_task_id).scan_round,
            progress.scan_round,
        )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_amplifier_early_stop_publishes_without_unsampled_tail_and_keeps_plan_count(self):
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        grid = _grid(
            stage_task_id,
            "amplifier",
            frequencies=(1.0, 2.0),
            powers=(0.0, 10.0, 20.0, 30.0, 40.0),
        )
        _create(self.store, "amplifier", grid=grid)
        # 两个频点各自独立闭合轮次：1.0 全量扫完 5 点，2.0 第 4 点满足压缩早停。
        for scan_round, frequency, coordinates in (
            (1, 1.0, ((0.0, 20.0), (10.0, 20.0), (20.0, 19.5), (30.0, 19.0), (40.0, 18.0))),
            (
                2,
                2.0,
                (
                    (0.0, 20.0),
                    (10.0, 20.0),
                    (20.0, 20.0),
                    (30.0, 16.5),
                ),
            ),
        ):
            markers = CompletionMarkers(
                stage_task_id=stage_task_id,
                scan_round=scan_round,
                completed_frequencies=(frequency,),
            )
            coordinates_count = len(coordinates)
            for index, (power, gain) in enumerate(coordinates):
                is_last = index == coordinates_count - 1
                values = {
                    "target_input_power_dbm": power,
                    "input_power_dut_dbm": power,
                    "output_power_dut_dbm": power + gain,
                    "gain_db": gain,
                    "compression_db": 3.0,
                }
                if scan_round == 2 and is_last:
                    values["compression_reached"] = True
                scan_round_value = ScanRound(
                    stage_task_id=stage_task_id,
                    scan_round=scan_round,
                    status=(
                        ScanRoundStatus.COMPLETED
                        if is_last
                        else ScanRoundStatus.IN_PROGRESS
                    ),
                    started_at=ROUND_STARTED,
                    ended_at=ROUND_ENDED if is_last else None,
                )
                result = self.store.commit_point(
                    stage_task_id,
                    _point(
                        stage_task_id,
                        "amplifier",
                        scan_round=scan_round,
                        frequency=frequency,
                        power_dbm=power,
                        values=values,
                    ),
                    markers=markers,
                    scan_round=scan_round_value,
                )
                self.assertTrue(result.accepted)
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.planned_points_total, 10)
        self.assertEqual(progress.committed_valid_points, 9)
        self.assertFalse(progress.all_planned_points_valid)
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        formal_rounds = self.store.read_formal_result_rounds(stage_task_id)
        self.assertEqual({freq: rnd.scan_round for freq, rnd in formal_rounds.items()}, {1.0: 1, 2.0: 2})
        detail = self.store.load_task(stage_task_id)
        self.assertEqual(len(detail.points), 9, "压缩早停不得补写未采样功率点")

    def test_amplifier_publish_rejects_missing_frequency_unclosed_protection_and_unfinished_round(
        self,
    ):
        scenarios = (
            "missing_frequency",
            "unclosed",
            "fewer_than_three_partial",
            "protection",
            "unfinished_round",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
                grid = _grid(
                    stage_task_id,
                    "amplifier",
                    frequencies=(1.0, 2.0),
                    powers=(0.0, 10.0, 20.0),
                )
                _create(store, "amplifier", grid=grid)
                markers = _full_markers(grid)
                round_value = _round(stage_task_id, ended=False)
                if scenario == "missing_frequency":
                    coordinates = (
                        (1.0, 0.0),
                        (1.0, 10.0),
                        (1.0, 20.0),
                    )
                elif scenario == "fewer_than_three_partial":
                    coordinates = (
                        (1.0, 0.0),
                        (2.0, 0.0),
                        (2.0, 10.0),
                    )
                else:
                    coordinates = (
                        (1.0, 0.0),
                        (1.0, 10.0),
                        (1.0, 20.0),
                        (2.0, 0.0),
                        (2.0, 10.0),
                        (2.0, 20.0),
                    )
                if scenario == "unclosed":
                    markers = CompletionMarkers(
                        stage_task_id=stage_task_id,
                        scan_round=1,
                        completed_frequencies=(1.0,),
                    )
                for frequency, power in coordinates:
                    store.commit_point(
                        stage_task_id,
                        _point(
                            stage_task_id,
                            "amplifier",
                            frequency=frequency,
                            power_dbm=power,
                        ),
                        markers=markers,
                        scan_round=round_value,
                    )
                store.save_scan_round(stage_task_id, _round(stage_task_id))
                if scenario == "unfinished_round":
                    second_round = _round(stage_task_id, scan_round=2, ended=False)
                    store.commit_point(
                        stage_task_id,
                        _point(
                            stage_task_id,
                            "amplifier",
                            scan_round=2,
                            frequency=1.0,
                            power_dbm=0.0,
                        ),
                        markers=_full_markers(grid, scan_round=2),
                        scan_round=second_round,
                    )
                if scenario == "protection":
                    store.save_protection(
                        stage_task_id,
                        ProtectionRecord(
                            stage_task_id=stage_task_id,
                            triggered=True,
                            active=True,
                            trigger_reason="输入功率保护",
                            triggered_round=1,
                            triggered_point=_point(
                                stage_task_id,
                                "amplifier",
                                frequency=2.0,
                                power_dbm=10.0,
                            ).point,
                        ),
                    )
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason_code, "persisted_measurement_incomplete"
                )
                self.assertIs(
                    store.read_summary(stage_task_id).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )

    def test_driver_full_targets_publish_while_raw_only_is_rejected(self):
        stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
        grid = _grid(
            stage_task_id,
            "driver_mapping",
            frequencies=(1.0, 2.0),
            targets=(-10.0, -12.0),
        )
        _create(self.store, "driver_mapping", grid=grid)
        _commit_full_grid(
            self.store, stage_task_id, "driver_mapping", grid
        )
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.committed_valid_points, 4)
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        with tempfile.TemporaryDirectory() as directory:
            raw_store = _store(directory)
            raw_stage = build_stage_task_id(RUN_ID, "driver_mapping")
            raw_grid = _grid(
                raw_stage,
                "driver_mapping",
                frequencies=(1.0, 2.0),
                targets=(-10.0, -12.0),
            )
            _create(raw_store, "driver_mapping", grid=raw_grid)
            markers = _full_markers(raw_grid)
            round_value = _round(raw_stage, ended=False)
            for frequency, source in ((1.0, -3.0), (2.0, -4.0)):
                raw_store.commit_point(
                    raw_stage,
                    _raw_point(
                        raw_stage,
                        frequency=frequency,
                        source_power_dbm=source,
                    ),
                    markers=markers,
                    scan_round=round_value,
                )
            raw_progress = raw_store.read_progress(raw_stage)
            self.assertEqual(raw_progress.committed_valid_points, 0)
            raw_decision = raw_store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=raw_stage,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            )
            self.assertFalse(raw_decision.allowed)
            self.assertEqual(
                raw_decision.reason_code, "persisted_measurement_incomplete"
            )
            self.assertIs(
                raw_store.read_summary(raw_stage).delivery_status,
                TaskDeliveryStatus.MEASURING,
            )

    def test_driver_closed_rounds_reject_invalid_upgrade_and_protected_append(self):
        stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
        grid = _grid(
            stage_task_id,
            "driver_mapping",
            frequencies=(1.0, 2.0),
            targets=(-10.0,),
        )
        _create(self.store, "driver_mapping", grid=grid)
        markers = _full_markers(grid)
        in_progress = _round(stage_task_id, ended=False)
        self.store.commit_point(
            stage_task_id,
            _raw_point(
                stage_task_id,
                frequency=1.0,
                source_power_dbm=-10.0,
                valid=False,
                complete=False,
            ),
            markers=markers,
            scan_round=in_progress,
        )
        self.store.save_scan_round(stage_task_id, _round(stage_task_id))
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                stage_task_id,
                _raw_point(stage_task_id, frequency=1.0, source_power_dbm=-10.0),
                markers=markers,
                scan_round=_round(stage_task_id),
            )

        with tempfile.TemporaryDirectory() as directory:
            protected_store = _store(directory)
            protected_id = build_stage_task_id(RUN_ID, "driver_mapping")
            protected_grid = _grid(
                protected_id,
                "driver_mapping",
                frequencies=(1.0, 2.0),
                targets=(-10.0,),
            )
            _create(protected_store, "driver_mapping", grid=protected_grid)
            protected_round = ScanRound(
                stage_task_id=protected_id,
                scan_round=1,
                status=ScanRoundStatus.PROTECTION_ABORTED,
                started_at=ROUND_STARTED,
                ended_at=ROUND_ENDED,
                protection_triggered=True,
            )
            protected_store.commit_point(
                protected_id,
                _raw_point(protected_id, frequency=1.0),
                markers=_full_markers(protected_grid),
                scan_round=_round(protected_id, ended=False),
            )
            protected_store.save_scan_round(protected_id, protected_round)
            with self.assertRaises(ResumeStoreError):
                protected_store.commit_point(
                    protected_id,
                    _raw_point(protected_id, frequency=2.0),
                    markers=_full_markers(protected_grid),
                    scan_round=protected_round,
                )
    def test_driver_mapping_cross_frequency_cross_round_publishes_and_dedupes_request(self):
        stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
        grid = _grid(
            stage_task_id,
            "driver_mapping",
            frequencies=(1.0, 2.0),
            targets=(-20.0, -19.0),
        )
        _create(self.store, "driver_mapping", grid=grid)
        round1 = ScanRound(
            stage_task_id=stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            started_at=ROUND_STARTED,
            ended_at=ROUND_ENDED,
        )
        markers1 = CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=1,
            completed_frequencies=(1.0,),
            completed_target_points=((1.0, -20.0), (1.0, -19.0)),
        )
        _commit_driver_round_frequency(
            self.store,
            stage_task_id,
            grid,
            scan_round=1,
            round_value=round1,
            frequency=1.0,
            markers=markers1,
        )
        round2 = ScanRound(
            stage_task_id=stage_task_id,
            scan_round=2,
            status=ScanRoundStatus.COMPLETED,
            started_at=ROUND_STARTED,
            ended_at=ROUND_ENDED,
        )
        markers2 = CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=2,
            completed_frequencies=(2.0,),
            completed_target_points=((2.0, -20.0), (2.0, -19.0)),
        )
        _commit_driver_round_frequency(
            self.store,
            stage_task_id,
            grid,
            scan_round=2,
            round_value=round2,
            frequency=2.0,
            markers=markers2,
        )
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.scan_round, 2)
        self.assertEqual(progress.planned_points_total, 4)
        self.assertEqual(progress.committed_valid_points, 2)
        self.assertEqual(progress.markers.completed_frequencies, (2.0,))
        self.assertEqual(
            progress.markers.completed_target_points,
            ((2.0, -20.0), (2.0, -19.0)),
        )
        self.assertFalse(progress.all_planned_points_valid)
        self.assertFalse(progress.markers.is_grid_complete(grid))
        self.assertEqual(
            self.store.read_formal_result_round(stage_task_id).scan_round, 2
        )
        with _connect(self.database) as connection:
            self.assertTrue(
                self.store._persisted_measurement_complete(connection, stage_task_id)
            )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        before = _stage_snapshot(self.database, stage_task_id)
        with self.assertRaises(ResumeStoreError):
            self.store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=stage_task_id,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            )
        repeated = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(repeated.allowed)
        self.assertEqual(repeated.reason_code, "invalid_transition")
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        self.assertIs(
            _store(self._directory.name)
            .read_summary(stage_task_id)
            .delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_driver_mapping_guard_rejects_incomplete_protected_raw_only_and_mixed_rounds(self):
        scenarios = (
            "missing_frequency",
            "incomplete_targets",
            "raw_only",
            "protected_round",
            "incomplete_round",
            "old_complete_plus_current_incomplete",
            "old_complete_plus_latest_incomplete_one_frequency",
            "old_complete_plus_protected_higher",
            "mixed_status_in_progress_completed",
            "mixed_rounds_raw_target",
            "old_complete_not_stitched_with_target_only_new_round",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
                grid = _grid(
                    stage_task_id,
                    "driver_mapping",
                    frequencies=(1.0, 2.0),
                    targets=(-20.0, -19.0),
                )
                _create(store, "driver_mapping", grid=grid)

                def round_value(
                    number: int,
                    status: ScanRoundStatus = ScanRoundStatus.COMPLETED,
                    *,
                    protected: bool = False,
                ) -> ScanRound:
                    return ScanRound(
                        stage_task_id=stage_task_id,
                        scan_round=number,
                        status=status,
                        started_at=ROUND_STARTED,
                        ended_at=(
                            None
                            if status is ScanRoundStatus.IN_PROGRESS
                            else ROUND_ENDED
                        ),
                        protection_triggered=protected,
                    )

                def markers(number: int) -> CompletionMarkers:
                    return _full_markers(grid, scan_round=number)

                def commit_full(number: int, frequency: float, *, status=ScanRoundStatus.COMPLETED):
                    _commit_driver_round_frequency(
                        store,
                        stage_task_id,
                        grid,
                        scan_round=number,
                        round_value=round_value(number, status),
                        frequency=frequency,
                        markers=markers(number),
                    )

                if scenario == "missing_frequency":
                    commit_full(1, 1.0)
                elif scenario == "incomplete_targets":
                    _commit_driver_round_frequency(
                        store,
                        stage_task_id,
                        grid,
                        scan_round=1,
                        round_value=round_value(1),
                        frequency=1.0,
                        markers=markers(1),
                        targets=(-20.0,),
                    )
                    commit_full(1, 2.0)
                elif scenario == "raw_only":
                    for frequency in (1.0, 2.0):
                        _commit_driver_round_frequency(
                            store,
                            stage_task_id,
                            grid,
                            scan_round=1,
                            round_value=round_value(1),
                            frequency=frequency,
                            markers=markers(1),
                            include_targets=False,
                        )
                elif scenario == "protected_round":
                    for frequency in (1.0, 2.0):
                        _commit_driver_round_frequency(
                            store,
                            stage_task_id,
                            grid,
                            scan_round=1,
                            round_value=round_value(
                                1,
                                ScanRoundStatus.PROTECTION_ABORTED,
                                protected=True,
                            ),
                            frequency=frequency,
                            markers=markers(1),
                        )
                elif scenario == "incomplete_round":
                    for frequency in (1.0, 2.0):
                        commit_full(
                            1,
                            frequency,
                            status=ScanRoundStatus.IN_PROGRESS,
                        )
                elif scenario == "old_complete_plus_current_incomplete":
                    for frequency in (1.0, 2.0):
                        commit_full(1, frequency)
                    for frequency in (1.0, 2.0):
                        commit_full(
                            2,
                            frequency,
                            status=ScanRoundStatus.IN_PROGRESS,
                        )
                elif scenario == "old_complete_plus_latest_incomplete_one_frequency":
                    for frequency in (1.0, 2.0):
                        commit_full(1, frequency)
                    commit_full(
                        2,
                        1.0,
                        status=ScanRoundStatus.IN_PROGRESS,
                    )
                elif scenario == "old_complete_plus_protected_higher":
                    for frequency in (1.0, 2.0):
                        commit_full(1, frequency)
                    for frequency in (1.0, 2.0):
                        _commit_driver_round_frequency(
                            store,
                            stage_task_id,
                            grid,
                            scan_round=2,
                            round_value=round_value(
                                2,
                                ScanRoundStatus.PROTECTION_ABORTED,
                                protected=True,
                            ),
                            frequency=frequency,
                            markers=markers(2),
                        )
                elif scenario == "mixed_status_in_progress_completed":
                    _commit_driver_round_frequency(
                        store,
                        stage_task_id,
                        grid,
                        scan_round=1,
                        round_value=round_value(
                            1, ScanRoundStatus.IN_PROGRESS
                        ),
                        frequency=1.0,
                        markers=markers(1),
                    )
                    commit_full(2, 2.0)
                elif scenario == "mixed_rounds_raw_target":
                    for frequency in (1.0, 2.0):
                        _commit_driver_round_frequency(
                            store,
                            stage_task_id,
                            grid,
                            scan_round=1,
                            round_value=round_value(
                                1, ScanRoundStatus.IN_PROGRESS
                            ),
                            frequency=frequency,
                            markers=markers(1),
                            include_targets=False,
                        )
                    for frequency in (1.0, 2.0):
                        _commit_driver_round_frequency(
                            store,
                            stage_task_id,
                            grid,
                            scan_round=2,
                            round_value=round_value(2),
                            frequency=frequency,
                            markers=markers(2),
                            include_raw=False,
                        )
                elif scenario == "old_complete_not_stitched_with_target_only_new_round":
                    for frequency in (1.0, 2.0):
                        commit_full(1, frequency)
                    _commit_driver_round_frequency(
                        store,
                        stage_task_id,
                        grid,
                        scan_round=2,
                        round_value=round_value(2),
                        frequency=1.0,
                        markers=markers(2),
                        include_raw=False,
                    )
                with _connect(store.database_path) as connection:
                    self.assertFalse(
                        store._persisted_measurement_complete(
                            connection, stage_task_id
                        ),
                        scenario,
                    )
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed, scenario)
                self.assertEqual(
                    decision.reason_code,
                    "persisted_measurement_incomplete",
                    scenario,
                )
                self.assertIs(
                    store.read_summary(stage_task_id).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                    scenario,
                )

    def test_driver_mapping_formal_round_selects_latest_complete_non_protected(self):
        stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
        grid = _grid(
            stage_task_id,
            "driver_mapping",
            frequencies=(1.0,),
            targets=(-10.0,),
        )
        _create(self.store, "driver_mapping", grid=grid)
        for scan_round, status, protected in (
            (1, ScanRoundStatus.COMPLETED, False),
            (2, ScanRoundStatus.COMPLETED, False),
        ):
            round_value = ScanRound(
                stage_task_id=stage_task_id,
                scan_round=scan_round,
                status=status,
                started_at=ROUND_STARTED,
                ended_at=ROUND_ENDED,
                protection_triggered=protected,
            )
            _commit_driver_round_frequency(
                self.store,
                stage_task_id,
                grid,
                scan_round=scan_round,
                round_value=round_value,
                frequency=1.0,
                markers=_full_markers(grid, scan_round=scan_round),
            )
        self.assertEqual(
            self.store.read_formal_result_round(stage_task_id).scan_round, 2
        )
        with _connect(self.database) as connection:
            self.assertTrue(
                self.store._persisted_measurement_complete(connection, stage_task_id)
            )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_driver_mapping_formal_round_rejects_higher_unfinished_or_protected_with_points(self):
        for scenario in ("in_progress", "protected"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
                grid = _grid(
                    stage_task_id,
                    "driver_mapping",
                    frequencies=(1.0, 2.0),
                    targets=(-10.0,),
                )
                _create(store, "driver_mapping", grid=grid)
                round1 = ScanRound(
                    stage_task_id=stage_task_id,
                    scan_round=1,
                    status=ScanRoundStatus.COMPLETED,
                    started_at=ROUND_STARTED,
                    ended_at=ROUND_ENDED,
                )
                for frequency in (1.0, 2.0):
                    _commit_driver_round_frequency(
                        store,
                        stage_task_id,
                        grid,
                        scan_round=1,
                        round_value=round1,
                        frequency=frequency,
                        markers=_full_markers(grid, scan_round=1),
                    )
                if scenario == "in_progress":
                    round2 = ScanRound(
                        stage_task_id=stage_task_id,
                        scan_round=2,
                        status=ScanRoundStatus.IN_PROGRESS,
                        started_at=ROUND_STARTED,
                    )
                else:
                    round2 = ScanRound(
                        stage_task_id=stage_task_id,
                        scan_round=2,
                        status=ScanRoundStatus.PROTECTION_ABORTED,
                        started_at=ROUND_STARTED,
                        ended_at=ROUND_ENDED,
                        protection_triggered=True,
                    )
                _commit_driver_round_frequency(
                    store,
                    stage_task_id,
                    grid,
                    scan_round=2,
                    round_value=round2,
                    frequency=1.0,
                    markers=_full_markers(grid, scan_round=2),
                )
                with _connect(store.database_path) as connection:
                    self.assertFalse(
                        store._persisted_measurement_complete(
                            connection, stage_task_id
                        )
                    )
                with self.assertRaises(ResumeStoreError):
                    store.read_formal_result_round(stage_task_id)
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason_code, "persisted_measurement_incomplete"
                )
                self.assertIs(
                    store.read_summary(stage_task_id).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )

    def test_driver_mapping_point_body_contract_rejects_missing_invalid_and_mismatched_fields(self):
        canonical_raw = {
            "source_power_dbm": -11.0,
            "driver_output_power_dbm": -10.0,
            "gain_db": 1.0,
            "analyzer_raw_dbm": -20.0,
        }
        canonical_target = {
            "target_input_power_dbm": -10.0,
            "source_power_dbm": -11.0,
            "driver_output_power_dbm": -10.0,
            "gain_db": 1.0,
        }
        bad_raw_bodies = {
            "missing_analyzer_raw": {
                key: value for key, value in canonical_raw.items()
                if key != "analyzer_raw_dbm"
            },
            "null_source": {**canonical_raw, "source_power_dbm": None},
            "bool_gain": {**canonical_raw, "gain_db": True},
            "non_finite_raw": {**canonical_raw, "analyzer_raw_dbm": float("nan")},
            "raw_identity_mismatch": {
                **canonical_raw,
                "source_power_dbm": -12.0,
                "gain_db": 2.0,
            },
            "raw_gain_mismatch": {**canonical_raw, "gain_db": 2.0},
        }
        bad_target_bodies = {
            "missing_gain": {
                key: value for key, value in canonical_target.items()
                if key != "gain_db"
            },
            "null_output": {**canonical_target, "driver_output_power_dbm": None},
            "bool_target": {**canonical_target, "target_input_power_dbm": True},
            "non_finite_output": {
                **canonical_target, "driver_output_power_dbm": float("inf")
            },
            "target_identity_mismatch": {
                **canonical_target,
                "target_input_power_dbm": -9.0,
                "source_power_dbm": -10.0,
                "driver_output_power_dbm": -9.0,
                "gain_db": 1.0,
            },
            "target_output_out_of_tolerance": {
                **canonical_target,
                "driver_output_power_dbm": -9.5,
                "gain_db": 1.5,
            },
        }
        for kind, bad_bodies in (
            ("raw", bad_raw_bodies),
            ("target", bad_target_bodies),
        ):
            for label, bad_values in bad_bodies.items():
                with self.subTest(kind=kind, body=label), tempfile.TemporaryDirectory() as directory:
                    store = _store(directory)
                    stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
                    grid = _grid(
                        stage_task_id,
                        "driver_mapping",
                        frequencies=(1.0,),
                        targets=(-10.0,),
                    )
                    _create(store, "driver_mapping", grid=grid)
                    if kind == "raw":
                        bad_point = _raw_point(
                            stage_task_id,
                            frequency=1.0,
                            source_power_dbm=-11.0,
                            values=bad_values,
                        )
                    else:
                        bad_point = _point(
                            stage_task_id,
                            "driver_mapping",
                            frequency=1.0,
                            target_input_dbm=-10.0,
                            values=bad_values,
                        )
                    before = _stage_snapshot(store.database_path, stage_task_id)
                    with self.assertRaises(ResumeStoreError):
                        store.commit_point(
                            stage_task_id,
                            bad_point,
                            markers=_full_markers(grid),
                            scan_round=_round(stage_task_id),
                        )
                    self.assertEqual(
                        _stage_snapshot(store.database_path, stage_task_id), before
                    )

    def test_driver_mapping_persisted_guard_rejects_tampered_point_bodies_and_relations(self):
        bad_target_bodies = {
            "missing_field": {
                "target_input_power_dbm": -10.0,
                "source_power_dbm": -11.0,
                "gain_db": 1.0,
            },
            "null_field": {
                "target_input_power_dbm": -10.0,
                "source_power_dbm": None,
                "driver_output_power_dbm": -10.0,
                "gain_db": 1.0,
            },
            "bool_field": {
                "target_input_power_dbm": -10.0,
                "source_power_dbm": -11.0,
                "driver_output_power_dbm": -10.0,
                "gain_db": True,
            },
            "non_finite_field": {
                "target_input_power_dbm": -10.0,
                "source_power_dbm": -11.0,
                "driver_output_power_dbm": -10.0,
                "gain_db": float("nan"),
            },
            "identity_mismatch": {
                "target_input_power_dbm": -9.0,
                "source_power_dbm": -10.0,
                "driver_output_power_dbm": -9.0,
                "gain_db": 1.0,
            },
            "output_out_of_tolerance": {
                "target_input_power_dbm": -10.0,
                "source_power_dbm": -11.0,
                "driver_output_power_dbm": -9.5,
                "gain_db": 1.5,
            },
        }
        for label, body in bad_target_bodies.items():
            with self.subTest(tamper=label), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
                grid = _grid(
                    stage_task_id,
                    "driver_mapping",
                    frequencies=(1.0,),
                    targets=(-10.0,),
                )
                _create(store, "driver_mapping", grid=grid)
                _commit_driver_round_frequency(
                    store,
                    stage_task_id,
                    grid,
                    scan_round=1,
                    round_value=_round(stage_task_id),
                    frequency=1.0,
                    markers=_full_markers(grid),
                )
                with _connect(store.database_path) as connection:
                    self.assertTrue(
                        store._persisted_measurement_complete(
                            connection, stage_task_id
                        )
                    )
                    connection.execute(
                        "UPDATE points SET values_json = ? "
                        "WHERE stage_task_id = ? AND point_kind = ?",
                        (
                            json.dumps(body, ensure_ascii=False),
                            stage_task_id,
                            POINT_KIND_TARGET,
                        ),
                    )
                with _connect(store.database_path) as connection:
                    self.assertIsNone(
                        store._persisted_driver_points(
                            connection, stage_task_id
                        )
                    )
                    self.assertFalse(
                        store._persisted_measurement_complete(
                            connection, stage_task_id
                        )
                    )
                with self.assertRaises(ResumeStoreError):
                    store.read_formal_result_round(stage_task_id)
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason_code,
                    "persisted_measurement_incomplete",
                )
                self.assertIs(
                    store.read_summary(stage_task_id).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )

        relation_tampers = {
            "raw_output_not_matching_target": (
                POINT_KIND_DRIVER_RAW,
                {
                    "source_power_dbm": -11.0,
                    "driver_output_power_dbm": -9.5,
                    "gain_db": 1.5,
                    "analyzer_raw_dbm": -19.5,
                },
            ),
            "target_source_outside_raw_range": (
                POINT_KIND_TARGET,
                {
                    "target_input_power_dbm": -10.0,
                    "source_power_dbm": 50.0,
                    "driver_output_power_dbm": -10.0,
                    "gain_db": -60.0,
                },
            ),
        }
        for label, (kind, body) in relation_tampers.items():
            with self.subTest(tamper=label), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
                grid = _grid(
                    stage_task_id,
                    "driver_mapping",
                    frequencies=(1.0,),
                    targets=(-10.0,),
                )
                _create(store, "driver_mapping", grid=grid)
                _commit_driver_round_frequency(
                    store,
                    stage_task_id,
                    grid,
                    scan_round=1,
                    round_value=_round(stage_task_id),
                    frequency=1.0,
                    markers=_full_markers(grid),
                )
                with _connect(store.database_path) as connection:
                    connection.execute(
                        "UPDATE points SET values_json = ? "
                        "WHERE stage_task_id = ? AND point_kind = ?",
                        (
                            json.dumps(body, ensure_ascii=False),
                            stage_task_id,
                            kind,
                        ),
                    )
                with _connect(store.database_path) as connection:
                    self.assertIsNotNone(
                        store._persisted_driver_points(
                            connection, stage_task_id
                        )
                    )
                    self.assertFalse(
                        store._persisted_measurement_complete(
                            connection, stage_task_id
                        )
                    )
                with self.assertRaises(ResumeStoreError):
                    store.read_formal_result_round(stage_task_id)
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=_full_facts(),
                    )
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason_code,
                    "persisted_measurement_incomplete",
                )

        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            stage_task_id = build_stage_task_id(RUN_ID, "driver_mapping")
            grid = _grid(
                stage_task_id,
                "driver_mapping",
                frequencies=(1.0,),
                targets=(-10.0,),
            )
            _create(store, "driver_mapping", grid=grid)
            _commit_driver_round_frequency(
                store,
                stage_task_id,
                grid,
                scan_round=1,
                round_value=_round(stage_task_id),
                frequency=1.0,
                markers=_full_markers(grid),
            )
            with _connect(store.database_path) as connection:
                connection.execute(
                    "DELETE FROM points WHERE stage_task_id = ? AND point_kind = ?",
                    (stage_task_id, POINT_KIND_DRIVER_RAW),
                )
            with _connect(store.database_path) as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(
                        connection, stage_task_id
                    )
                )
            decision = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=stage_task_id,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(
                decision.reason_code,
                "persisted_measurement_incomplete",
            )

    def test_published_stage_rejects_point_round_and_protection_writes(self):
        stage_task_id = _create(self.store, "cable_loss")
        grid = _grid(stage_task_id, "cable_loss")
        self._publish(stage_task_id, "cable_loss")
        before = _stage_snapshot(self.database, stage_task_id)
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                stage_task_id,
                _point(
                    stage_task_id,
                    "cable_loss",
                    scan_round=2,
                    frequency=1.0,
                ),
                markers=_full_markers(grid, scan_round=2),
                scan_round=_round(stage_task_id, scan_round=2),
            )
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        with self.assertRaises(ResumeStoreError):
            self.store.save_scan_round(
                stage_task_id, _round(stage_task_id, scan_round=2)
            )
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        with self.assertRaises(ResumeStoreError):
            self.store.save_protection(
                stage_task_id,
                ProtectionRecord(
                    stage_task_id=stage_task_id,
                    triggered=True,
                    active=True,
                    trigger_reason="保护",
                    triggered_round=1,
                    triggered_point=_point(stage_task_id, "cable_loss").point,
                ),
            )
        self.assertEqual(_stage_snapshot(self.database, stage_task_id), before)
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_write_transaction_uses_immediate_begin_with_busy_timeout(self):
        stage_task_id = _create(self.store, "cable_loss")
        other = SqliteResumeStore(
            self.database, busy_timeout_ms=0, create_schema=False
        )
        with self.store._transaction() as connection:
            self.assertIsNone(connection.isolation_level)
            self.assertTrue(connection.in_transaction)
            with self.assertRaises(ResumeStoreError) as caught:
                with other._transaction():
                    pass
            self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)
        self.assertEqual(
            self.store.read_progress(stage_task_id).committed_valid_points, 0
        )

    def test_legal_publish_and_delivery_are_stage_scoped(self):
        cable = _create(self.store, "cable_loss")
        driver = _create(self.store, "driver_mapping")
        self._pending_delivery(cable, "cable_loss")
        final = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=cable,
                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                target=TaskDeliveryStatus.DELIVERED,
                facts=_full_facts(),
            )
        )
        self.assertTrue(final.allowed)
        self.assertIs(self.store.read_summary(cable).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertIs(
            self.store.read_summary(driver).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_publish_delivery_guards_require_registration_and_artifacts(self):
        cable = _create(self.store, "cable_loss")
        self._publish(cable, "cable_loss")
        rejected = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=cable,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(),
            )
        )
        self.assertFalse(rejected.allowed)
        self.assertEqual(rejected.reason_code, "publish_eligibility_not_passed")
        no_artifact = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=cable,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(
                    publish_eligibility_passed=True,
                    formal_result_registered=True,
                ),
            )
        )
        self.assertTrue(no_artifact.allowed)

    def test_delivery_conflict_keeps_status_and_persists_unresolved_intent(self):
        cable = _create(self.store, "cable_loss")
        driver = _create(self.store, "driver_mapping")
        self._pending_delivery(cable, "cable_loss")
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=cable,
                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                target=TaskDeliveryStatus.DELIVERED,
                facts=DeliveryFacts(manifest_fact_conflict=True),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.conflict)
        self.assertIs(
            self.store.read_summary(cable).delivery_status,
            TaskDeliveryStatus.PENDING_DELIVERY,
        )
        with _connect(self.database) as connection:
            rows = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ?", (cable,)
            ).fetchall()
            other = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ?", (driver,)
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "unresolved")
        self.assertEqual(rows[0]["reason"], DELIVERY_CONFLICT_REASON)
        self.assertEqual(rows[0]["operation_id"], "delivery_conflict")
        self.assertEqual(rows[0]["run_id"], RUN_ID)
        self.assertIsNone(rows[0]["measurement_id"])
        self.assertEqual(other, [])

    def test_stale_expected_status_and_illegal_transition_are_rejected(self):
        stage_task_id = _create(self.store, "amplifier")
        with self.assertRaises(ResumeStoreError):
            self.store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=stage_task_id,
                    expected_current=TaskDeliveryStatus.DELIVERED,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            )
        illegal = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.DELIVERED,
                facts=_full_facts(),
            )
        )
        self.assertFalse(illegal.allowed)
        self.assertEqual(illegal.reason_code, "invalid_transition")
        self.assertIs(
            self.store.read_summary(stage_task_id).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )


class ResumeStoreHistoryAndManagementTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.database = Path(self._directory.name) / "resume.sqlite3"
        self.store = _store(self._directory.name)

    def tearDown(self):
        self._directory.cleanup()

    def test_delete_only_removes_target_stage_rows(self):
        cable = _create(self.store, "cable_loss")
        driver = _create(self.store, "driver_mapping")
        amplifier = _create(self.store, "amplifier")
        for stage_task_id, stage in ((cable, "cable_loss"), (driver, "driver_mapping"), (amplifier, "amplifier")):
            _commit(self.store, stage_task_id, stage)
        driver_before = _stage_snapshot(self.database, driver)
        amplifier_before = _stage_snapshot(self.database, amplifier)
        self.store.retire_unfinished_task(cable)
        self.assertEqual(len(self.store.list_tasks()), 2)
        self.assertEqual(_stage_snapshot(self.database, driver), driver_before)
        self.assertEqual(_stage_snapshot(self.database, amplifier), amplifier_before)
        with self.assertRaises(ResumeStoreError):
            self.store.read_summary(cable)

    def test_attempt_interruption_recovery_and_protection_roundtrip(self):
        stage_task_id = _create(self.store, "driver_mapping")
        active = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=1,
            started_at=ROUND_STARTED,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )
        self.store.save_attempt(stage_task_id, active)
        stopped = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=2,
            started_at=ROUND_STARTED,
            ended_at=ROUND_ENDED,
            outcome=AttemptOutcome.STOPPED,
            interruption=InterruptionRecord(
                stage_task_id=stage_task_id,
                attempt_id=2,
                started_at=ROUND_STARTED,
                interrupted_at=ROUND_ENDED,
                time_known=True,
                reason_known=True,
                kind=InterruptionKind.MANUAL_STOP,
                abnormal=False,
            ),
        )
        self.store.save_attempt(stage_task_id, stopped)
        self.assertEqual(
            self.store.read_summary(stage_task_id).last_interruption.attempt_id, 2
        )
        self.store.save_attempt(
            stage_task_id,
            AttemptRecord(
                stage_task_id=stage_task_id,
                attempt_id=3,
                started_at=ROUND_ENDED,
                ended_at=None,
                outcome=AttemptOutcome.ACTIVE,
            ),
        )
        self.assertEqual(
            self.store.read_summary(stage_task_id).last_interruption.attempt_id, 2,
            "后续活动尝试不得清除上一次中断记录",
        )
        recovery = RecoveryRecord(
            stage_task_id=stage_task_id,
            attempt_id=4,
            resumed_at=ROUND_ENDED,
            start_position=ResumeStartPosition(
                stage_task_id=stage_task_id,
                stage="driver_mapping",
                scan_round=2,
                path=None,
                frequency_ghz=1.0,
                power_dbm=None,
                target_input_dbm=-10.0,
                reason="unfinished_frequency_group",
            ),
            explicit_continue=True,
            safety_check_id="safety-1",
        )
        self.store.save_recovery(stage_task_id, recovery)
        triggered_point = _point(stage_task_id, "driver_mapping").point
        self.store.save_protection(
            stage_task_id,
            ProtectionRecord(
                stage_task_id=stage_task_id,
                triggered=True,
                active=True,
                trigger_reason="功率超限",
                triggered_round=1,
                triggered_point=triggered_point,
            ),
        )
        summary = self.store.read_summary(stage_task_id)
        self.assertTrue(summary.requires_protection_clearance)
        detail = self.store.load_task(stage_task_id)
        self.assertEqual(len(detail.attempts), 3)
        self.assertEqual(detail.attempts[-2].outcome, AttemptOutcome.STOPPED)
        self.assertEqual(detail.attempts[-1].outcome, AttemptOutcome.ACTIVE)
        self.assertEqual(detail.recoveries[0].safety_check_id, "safety-1")
        self.assertEqual(detail.summary.protection.triggered_point, triggered_point)
        self.store.save_protection(
            stage_task_id,
            ProtectionRecord(
                stage_task_id=stage_task_id,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="功率超限",
                triggered_round=1,
                triggered_point=triggered_point,
                cleared_at=ROUND_ENDED,
            ),
        )
        self.assertFalse(self.store.read_summary(stage_task_id).requires_protection_clearance)

    def test_old_scan_round_is_read_only(self):
        stage_task_id = _create(self.store, "amplifier")
        _commit(self.store, stage_task_id, "amplifier", scan_round=1)
        _commit(self.store, stage_task_id, "amplifier", scan_round=2)
        with self.assertRaises(ResumeStoreError):
            _commit(self.store, stage_task_id, "amplifier", scan_round=1)
        self.assertEqual(len(self.store.load_task(stage_task_id).points), 2)

    def test_update_display_name_is_stage_scoped(self):
        cable = _create(self.store, "cable_loss")
        amplifier = _create(self.store, "amplifier")
        updated = self.store.update_display_name(cable, "线损-复测")
        self.assertEqual(updated.display_name, "线损-复测")
        self.assertIsNone(self.store.read_summary(amplifier).display_name)


class ResumeStoreFileBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.database = Path(self._directory.name) / "resume.sqlite3"

    def tearDown(self):
        self._directory.cleanup()

    def test_busy_timeout_rejects_values_outside_sqlite_integer_range(self):
        with self.assertRaises(ValueError):
            SqliteResumeStore(
                self.database,
                busy_timeout_ms=2**31,
            )
        with self.assertRaises(ValueError):
            SqliteResumeStore(
                self.database,
                busy_timeout_ms=10**400,
            )

    def test_run_store_path_and_companions_are_derived_without_creation(self):
        run_directory = Path(self._directory.name) / "runs" / RUN_ID
        self.assertEqual(resume_store_path(run_directory), run_directory / "resume.sqlite3")
        companions = resume_companion_paths(resume_store_path(run_directory))
        self.assertEqual(
            companions,
            (
                run_directory / "resume.sqlite3-wal",
                run_directory / "resume.sqlite3-shm",
                run_directory / "resume.sqlite3-journal",
            ),
        )
        self.assertFalse(any(path.exists() for path in companions))

    def test_run_directory_layout_exposes_resume_store_boundary(self):
        root = Path(self._directory.name) / "runs"
        layout = RunDirectoryLayout(root, RUN_ID)
        layout.create_directories()
        self.assertEqual(layout.resume_store_path, layout.run_directory / "resume.sqlite3")
        self.assertEqual(
            layout.resume_store_companion_paths,
            tuple(
                layout.resume_store_path.with_name(
                    layout.resume_store_path.name + suffix
                )
                for suffix in ("-wal", "-shm", "-journal")
            ),
        )
        self.assertFalse(layout.resume_store_path.exists())

    def test_read_only_store_never_writes_and_missing_store_lists_empty(self):
        missing = _store(self._directory.name, read_only=True, create_schema=False)
        self.assertFalse(missing.available)
        self.assertEqual(missing.list_tasks(), ())
        store = _store(self._directory.name)
        stage_task_id = _create(store, "cable_loss")
        read_only = _store(self._directory.name, read_only=True, create_schema=False)
        self.assertEqual(read_only.read_summary(stage_task_id).delivery_status, TaskDeliveryStatus.MEASURING)
        read_only.verify_integrity()
        with self.assertRaises(ResumeStoreError):
            _commit(read_only, stage_task_id, "cable_loss")
        with self.assertRaises(ResumeStoreError):
            read_only.retire_unfinished_task(stage_task_id)

    def test_injected_journal_mode_is_applied(self):
        store = _store(self._directory.name, journal_mode="DELETE")
        stage_task_id = _create(store, "amplifier")
        with _connect(self.database) as connection:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "delete")
        reopened = _store(self._directory.name, journal_mode="WAL")
        self.assertEqual(reopened.read_summary(stage_task_id).stage, "amplifier")
        with _connect(self.database) as connection:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

    def test_backup_creates_an_independent_readable_copy(self):
        store = _store(self._directory.name, journal_mode="WAL")
        stage_task_id = _create(store, "driver_mapping")
        _commit(store, stage_task_id, "driver_mapping")
        self.assertIn(self.database, resume_files_present(Path(self._directory.name)))
        backup = backup_resume_database(
            self.database, Path(self._directory.name) / "backup" / "resume.sqlite3"
        )
        read_only = SqliteResumeStore(
            backup, read_only=True, create_schema=False
        )
        summary = read_only.read_summary(stage_task_id)
        self.assertEqual(summary.stage, "driver_mapping")
        self.assertEqual(summary.progress.committed_valid_points, 1)

    def test_store_requires_existing_run_container_directory(self):
        missing_parent = Path(self._directory.name) / "missing-run"
        with self.assertRaises(FileNotFoundError):
            SqliteResumeStore(missing_parent / "resume.sqlite3")
        self.assertFalse(missing_parent.exists())


class ResumeConfigCrossCheckTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.database = Path(self._directory.name) / "resume.sqlite3"
        self.store = _store(self._directory.name)

    def tearDown(self):
        self._directory.cleanup()

    def test_frozen_config_matches_run_snapshot_and_detects_drift(self):
        stage_task_id = _create(self.store, "cable_loss")
        repository = _FakeRunRepository(dict(RUN_CONFIG), dict(HARDWARE_CONFIG))
        document = verify_stage_task_config_snapshot(
            repository, self.store, stage_task_id
        )
        self.assertEqual(document.kind, FrozenDocumentKind.CONFIG)
        drifted = _FakeRunRepository(
            dict(RUN_CONFIG, run_id="changed"), dict(HARDWARE_CONFIG)
        )
        with self.assertRaises(RunIntegrityError):
            verify_stage_task_config_snapshot(drifted, self.store, stage_task_id)
        missing_hardware = _FakeRunRepository(
            dict(RUN_CONFIG), dict(HARDWARE_CONFIG, schema_version=2)
        )
        with self.assertRaises(RunIntegrityError):
            verify_stage_task_config_snapshot(missing_hardware, self.store, stage_task_id)


@contextmanager
def _raw_conn(path, *, isolation_level=None):
    connection = sqlite3.connect(str(path), isolation_level=isolation_level)
    try:
        yield connection
        if isolation_level is not None:
            connection.commit()
    finally:
        connection.close()


def _delete_test_run_repository(run_directory, database_path, *, manifest=None):
    """S1.4d 单测辅助：为使用显式容器布局路径的 fake 路由提供端口。"""
    from types import SimpleNamespace

    from domain.run.models import default_manifest

    run_dir = Path(run_directory)

    class _Repo:
        def layout(self, run_id):
            return SimpleNamespace(
                run_id=run_id,
                run_directory=run_dir,
                resume_store_path=Path(database_path),
                config_path=run_dir / "config.json",
            )

        def load_manifest(self, run_id):
            if manifest is not None:
                return manifest
            return default_manifest(run_id, created_at=CREATED_AT)

    return _Repo()


def _sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None


def _directory_snapshot(directory):
    """目录项快照：按 a ③ 对 ``-shm`` 共享内存只记录存在性，主库/``-wal`` 记 SHA-256。"""
    snapshot = {}
    for path in sorted(Path(directory).iterdir()):
        if path.name.endswith("-shm"):
            snapshot[path.name] = "<shm-exists>"
        else:
            snapshot[path.name] = _sha256_file(path) if path.is_file() else "<dir>"
    return snapshot


class ResumeRetireUnfinishedTaskTests(unittest.TestCase):
    """S1.4a ⑦ ``retire_unfinished_task`` 基础原语、墓碑防复用与审计摘要。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.directory = Path(self._directory.name)
        self.database = self.directory / "resume.sqlite3"
        self.store = SqliteResumeStore(
            self.database,
            journal_mode="WAL",
            synchronous="FULL",
            clock=lambda: "2026-12-24T12:00:00Z",
        )

    def _close_attempt(self, stage_task_id, outcome, *, attempt_id=1):
        ended = outcome is not AttemptOutcome.INTERRUPTED
        interruption = InterruptionRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=ROUND_STARTED,
            interrupted_at=ROUND_ENDED if ended or outcome is AttemptOutcome.INTERRUPTED else None,
            time_known=True,
            reason_known=True,
            kind=(
                InterruptionKind.MANUAL_STOP
                if outcome is AttemptOutcome.STOPPED
                else InterruptionKind.ABNORMAL_EXIT
            ),
            abnormal=outcome is not AttemptOutcome.STOPPED,
        )
        record = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=ROUND_STARTED,
            ended_at=ROUND_ENDED if ended else None,
            outcome=outcome,
            interruption=interruption,
        )
        self.store.save_attempt(stage_task_id, record)

    def _tombstone_rows(self):
        with _connect(self.database) as connection:
            return tuple(
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM retired_stage_task_ids ORDER BY stage_task_id"
                ).fetchall()
            )

    def test_non_measuring_delivery_states_and_pseudo_lifecycle_all_rejected(self):
        # 交付态为 PENDING_PUBLISH 但生命周期为 STOPPED 的组合同样拒绝。
        cable = _create(self.store, "cable_loss")
        grid = _grid(cable, "cable_loss")
        _commit_full_grid(self.store, cable, "cable_loss", grid)
        self.store.save_attempt(
            cable,
            AttemptRecord(
                stage_task_id=cable,
                attempt_id=1,
                started_at=ROUND_STARTED,
                ended_at=ROUND_ENDED,
                outcome=AttemptOutcome.STOPPED,
                interruption=InterruptionRecord(
                    stage_task_id=cable,
                    attempt_id=1,
                    started_at=ROUND_STARTED,
                    interrupted_at=ROUND_ENDED,
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.MANUAL_STOP,
                    abnormal=False,
                ),
            ),
        )
        from domain.resume.models import ResumeLifecycleState

        self.assertIs(
            self.store.read_summary(cable).resume_state, ResumeLifecycleState.STOPPED
        )
        self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=cable,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        with self.assertRaises(ResumeStoreError) as caught:
            self.store.retire_unfinished_task(cable)
        self.assertEqual(caught.exception.reason_code, "delivery_state_not_measuring")
        self.assertIsNotNone(self.store.read_summary(cable))

        # 其余五种非 MEASURING 交付态逐一在 store 层验证拒绝。
        statuses = [
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        ]
        for status in statuses:
            with self.subTest(delivery_status=status.value):
                # 每个交付态用独立临时库保证阶段隔离不串扰。
                sub_dir = self.directory / f"deliv-{status.value}"
                sub_dir.mkdir()
                sub_store = SqliteResumeStore(sub_dir / "resume.sqlite3")
                sid = build_stage_task_id(RUN_ID, "amplifier")
                sub_store.create_task(
                    CreateResumeTaskRequest(
                        identity=StageTaskIdentity.create(RUN_ID, "amplifier"),
                        grid=_grid(sid, "amplifier"),
                        created_at=CREATED_AT,
                        frozen_documents=(_config_document(sid),),
                    )
                )
                # 直接以 SQL 设置 delivery_status（状态表结构与镜像触发器保持同步，
                # 此处只测原语交付态守卫，不越权重写正式转换表测试）。
                with _raw_conn(sub_dir / "resume.sqlite3", isolation_level=None) as raw:
                    raw.execute(
                        "UPDATE stage_tasks SET delivery_status = ? WHERE stage_task_id = ?",
                        (status.value, sid),
                    )
                with self.assertRaises(ResumeStoreError) as state_error:
                    sub_store.retire_unfinished_task(sid)
                self.assertEqual(
                    state_error.exception.reason_code, "delivery_state_not_measuring"
                )
                self.assertIsNotNone(sub_store.read_summary(sid))

    def test_four_lifecycle_positive_controls_all_allowed_without_fake_stop(self):
        from domain.resume.models import ResumeLifecycleState

        # 1) 无尝试 MEASURING
        m0 = _create(self.store, "cable_loss")
        # 2) STOPPED 已关闭尝试
        m_stop = build_stage_task_id(RUN_ID, "amplifier")
        self.store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(RUN_ID, "amplifier"),
                grid=_grid(m_stop, "amplifier"),
                created_at=CREATED_AT,
                frozen_documents=(_config_document(m_stop),),
            )
        )
        self._close_attempt(m_stop, AttemptOutcome.STOPPED)
        # 3) INTERRUPTED 已关闭尝试
        m_int = build_stage_task_id("20261223T010204Z_beef0001", "cable_loss")
        self.store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create("20261223T010204Z_beef0001", "cable_loss"),
                grid=_grid(m_int, "cable_loss"),
                created_at=CREATED_AT,
                frozen_documents=(_config_document(m_int),),
            )
        )
        self._close_attempt(m_int, AttemptOutcome.INTERRUPTED)
        # 4) PROTECTION_BLOCKED（保护状态 active=True 但无 ACTIVE 尝试、交付态仍 MEASURING）
        m_prot = build_stage_task_id("20261223T010205Z_beef0002", "amplifier")
        self.store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create("20261223T010205Z_beef0002", "amplifier"),
                grid=_grid(m_prot, "amplifier"),
                created_at=CREATED_AT,
                frozen_documents=(_config_document(m_prot),),
            )
        )
        self.store.save_protection(
            m_prot,
            ProtectionRecord(
                stage_task_id=m_prot,
                triggered=True,
                active=True,
                operator_cleared=False,
                trigger_reason="保护触发但尝试未 ACTIVE",
                triggered_round=1,
                triggered_point=_point(m_prot, "amplifier").point,
            ),
        )
        cases = (
            (m0, ResumeLifecycleState.MEASURING),
            (m_stop, ResumeLifecycleState.STOPPED),
            (m_int, ResumeLifecycleState.INTERRUPTED),
            (m_prot, ResumeLifecycleState.PROTECTION_BLOCKED),
        )
        for sid, expected_state in cases:
            with self.subTest(stage_task_id=sid, expected_state=expected_state):
                self.assertIs(
                    self.store.read_summary(sid).resume_state, expected_state
                )
                self.assertIs(
                    self.store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )
                op_id = self.store.retire_unfinished_task(sid)
                self.assertTrue(op_id)
                self.assertEqual(len(op_id), 32)
                with self.assertRaises(ResumeStoreError):
                    self.store.read_summary(sid)
        self.assertEqual(len(self.store.list_tasks()), 0)
        self.assertEqual(len(self._tombstone_rows()), 4)

    def test_active_attempt_rejected_then_reconciled_by_lease_and_deleted_after_release(self):
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership

        sid = _create(self.store, "cable_loss")
        self.store.save_attempt(
            sid,
            AttemptRecord(
                stage_task_id=sid,
                attempt_id=1,
                started_at=ROUND_STARTED,
                ended_at=None,
                outcome=AttemptOutcome.ACTIVE,
            ),
        )
        before_attempt = self.store.load_task(sid).attempts
        with self.assertRaises(ResumeStoreError) as caught:
            self.store.retire_unfinished_task(sid)
        self.assertEqual(caught.exception.reason_code, "active_attempt_unresolved")
        # 原 ACTIVE 行保持原样未被删除或推断改写
        self.assertEqual(self.store.load_task(sid).attempts, before_attempt)
        self.assertEqual(self._tombstone_rows(), ())

        # 合法测量租约持有者进入会话上下文独立凭证重整 ACTIVE -> INTERRUPTED
        ownership = ResumeSessionOwnership(self.directory)
        with ownership.session(RUN_ID, self.store) as lease:
            self.assertEqual(len(lease.reconciled_attempts), 1)
            reconciled = self.store.load_task(sid).attempts[0]
            self.assertIs(reconciled.outcome, AttemptOutcome.INTERRUPTED)
            self.assertFalse(reconciled.interruption.time_known)
            self.assertFalse(reconciled.interruption.reason_known)
            # 仍在租约上下文内 ACTIVE 已关闭；a 原语同事务检查 outcome='active'，管理锁在 b 收口
            # 本步按 a 范围验证租约退出释放会话锁后管理服务可删。
        from application.dto.resume import DeleteResumeTaskRequest
        from application.resume.management_service import ResumeManagementService

        management = ResumeManagementService(
            self.store,
            ownership=ownership,
            run_repository=_delete_test_run_repository(self.directory, self.database),
            resume_store_factory=lambda p: self.store,
        )
        result = management.delete_task(DeleteResumeTaskRequest(stage_task_id=sid))
        self.assertIsNone(result)
        self.assertEqual(len(self._tombstone_rows()), 1)
        tomb = self._tombstone_rows()[0]
        # 幂等重试经管理服务 → store 墓碑分支返回同一 delete_operation_id，墓碑字段不变。
        self.assertIsNone(management.delete_task(DeleteResumeTaskRequest(stage_task_id=sid)))
        self.assertEqual(self._tombstone_rows()[0], tomb)
        with _raw_conn(self.database) as raw:
            self.assertEqual(
                raw.execute(
                    "SELECT delete_operation_id FROM retired_stage_task_ids WHERE stage_task_id = ?",
                    (sid,),
                ).fetchone()[0],
                tomb["delete_operation_id"],
            )

    def test_publish_intents_not_found_idempotency_conflicts_digest_and_reuse_guard(self):
        sid = _create(self.store, "cable_loss")
        _commit(self.store, sid, "cable_loss")
        sibling = build_stage_task_id(RUN_ID, "amplifier")
        self.store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(RUN_ID, "amplifier"),
                grid=_grid(sibling, "amplifier"),
                created_at=CREATED_AT,
                frozen_documents=(_config_document(sibling),),
            )
        )
        _commit(self.store, sibling, "amplifier")
        sibling_before = _stage_snapshot(self.database, sibling)

        # 存在任意状态 publish_intents 均拒绝（注意先确保 delivery 为 MEASURING）
        with _raw_conn(self.database, isolation_level=None) as raw:
            _insert_test_publish_intent(raw, sid)
        with self.assertRaises(ResumeStoreError) as intent_error:
            self.store.retire_unfinished_task(sid)
        self.assertEqual(intent_error.exception.reason_code, "publish_intent_exists")
        with _raw_conn(self.database, isolation_level=None) as raw:
            raw.execute("DELETE FROM publish_intents WHERE stage_task_id = ?", (sid,))

        # 无目标行无墓碑拒绝且不写墓碑
        missing_id = build_stage_task_id("20261223T099999Z_nope0001", "cable_loss")
        with self.assertRaises(ResumeStoreError) as missing_error:
            self.store.retire_unfinished_task(missing_id)
        self.assertEqual(missing_error.exception.reason_code, "stage_task_not_found")
        self.assertEqual(self._tombstone_rows(), ())

        # 收集各表删前真实行数，验证 deleted_row_counts 与 audit_digest 独立重算
        counts_before = {}
        with _connect(self.database) as connection:
            from domain.resume.models import TASK_SCOPED_TABLES

            for table in TASK_SCOPED_TABLES:
                counts_before[table] = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                        (sid,),
                    ).fetchone()[0]
                )
            task_row = dict(
                connection.execute(
                    "SELECT * FROM stage_tasks WHERE stage_task_id = ?", (sid,)
                ).fetchone()
            )

        reason = "unit_test_retire"
        op_id = self.store.retire_unfinished_task(sid, reason_code=reason)
        self.assertEqual(len(op_id), 32)
        int(op_id, 16)  # UUID4 hex
        tombstones = self._tombstone_rows()
        self.assertEqual(len(tombstones), 1)
        tomb = tombstones[0]
        self.assertEqual(tomb["stage_task_id"], sid)
        self.assertEqual(tomb["run_id"], RUN_ID)
        self.assertEqual(tomb["stage"], "cable_loss")
        self.assertEqual(tomb["original_created_at"], CREATED_AT)
        self.assertEqual(tomb["retired_at"], "2026-12-24T12:00:00Z")
        self.assertEqual(tomb["delete_operation_id"], op_id)
        self.assertEqual(tomb["reason_code"], reason)

        # 所有目标行被删且兄弟行逐字段不变
        for table, remaining in _stage_snapshot(self.database, sid).items():
            self.assertEqual(remaining, (), f"{table} 残留目标行")
        self.assertEqual(_stage_snapshot(self.database, sibling), sibling_before)

        # 独立重算 11 键 canonical JSON audit_digest（键集合与计划 ① 完全一致）
        expected_keys = {
            "stage_task_id", "run_id", "stage", "measurement_type",
            "formal_result_schema_version", "original_created_at", "delivery_status",
            "retired_at", "delete_operation_id", "reason_code", "deleted_row_counts",
        }
        audit_input = {
            "stage_task_id": sid,
            "run_id": RUN_ID,
            "stage": "cable_loss",
            "measurement_type": task_row["measurement_type"],
            "formal_result_schema_version": task_row["formal_result_schema_version"],
            "original_created_at": CREATED_AT,
            "delivery_status": "MEASURING",
            "retired_at": tomb["retired_at"],
            "delete_operation_id": op_id,
            "reason_code": reason,
            "deleted_row_counts": {k: counts_before[k] for k in counts_before},
        }
        self.assertEqual(set(audit_input), expected_keys)
        self.assertTrue(all(isinstance(v, int) for v in audit_input["deleted_row_counts"].values()))
        self.assertEqual(len(audit_input["deleted_row_counts"]), 12)
        expected_digest = hashlib.sha256(
            json.dumps(
                audit_input,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(tomb["audit_digest"], expected_digest)

        # 幂等重试返回同一 delete_operation_id，墓碑行数与全部字段不变
        again = self.store.retire_unfinished_task(sid, reason_code="different_reason")
        self.assertEqual(again, op_id)
        self.assertEqual(self._tombstone_rows(), tombstones)
        self.assertEqual(_stage_snapshot(self.database, sibling), sibling_before)

        # create_task 防复用：同 stage_task_id（即使新 created_at）被墓碑拒绝
        with self.assertRaises(ResumeStoreError) as reuse_error:
            self.store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(RUN_ID, "cable_loss"),
                    grid=_grid(sid, "cable_loss"),
                    created_at="2026-12-25T00:00:00Z",
                    frozen_documents=(_config_document(sid),),
                )
            )
        self.assertEqual(reuse_error.exception.reason_code, "stage_task_id_retired")

        # 墓碑+活动行并存冲突拒绝（手工植入活动行验证冲突分支回滚）
        with _connect(self.database) as connection:
            connection.execute(
                """
                INSERT INTO stage_tasks (
                    stage_task_id, run_id, stage, created_at, measurement_type,
                    formal_result_schema_version, formal_result_status, delivery_status,
                    planned_frequencies_json, planned_paths_json, planned_target_inputs_json,
                    planned_power_points_json, planned_points_total
                ) VALUES (?, ?, 'cable_loss', ?, 'cable_loss', '1.0', 'completed', 'MEASURING',
                          '[1.0]', '["path1"]', '[]', '[]', 1)
                """,
                (sid, RUN_ID, CREATED_AT),
            )
        with self.assertRaises(ResumeStoreError) as conflict_error:
            self.store.retire_unfinished_task(sid)
        self.assertEqual(conflict_error.exception.reason_code, "tombstone_active_conflict")
        self.assertEqual(self._tombstone_rows(), tombstones)

        # 墓碑身份冲突防御分支（通过包装游标模拟 CHECK 外的损坏墓碑）：
        other_sid = build_stage_task_id(RUN_ID, "driver_mapping")
        forged = dict(
            stage_task_id=other_sid,
            run_id=RUN_ID,
            stage="cable_loss",  # 与 other_sid 解析的 driver_mapping 不一致
            delete_operation_id="a" * 32,
        )

        real_open_rw = self.store._open_rw_connection

        def open_with_forged(path_arg):
            conn = real_open_rw(path_arg)
            orig_execute = conn.execute

            def exec_proxy(sql, *a, **kw):
                result = orig_execute(sql, *a, **kw)
                if isinstance(sql, str) and "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?" in sql and a and a[0] in ((other_sid,), other_sid):
                    class _OneRow:
                        def fetchone(inner):
                            return forged
                    return _OneRow()
                return result

            return _ConnectionMethodProxy(conn, exec_proxy)

        with patch.object(self.store, "_open_rw_connection", side_effect=open_with_forged):
            with self.assertRaises(ResumeStoreError) as forge_err:
                self.store.retire_unfinished_task(other_sid)
        self.assertEqual(forge_err.exception.reason_code, "tombstone_identity_conflict")
        # 冲突拒绝整体回滚零写入：目标阶段其它兄弟行也未被误删（本例尚未删任何行）。
        self.assertNotIn(other_sid, [t["stage_task_id"] for t in self._tombstone_rows()])

        # 镜像不一致也拒绝：手工令 delivery_states 镜像与 stage_tasks 不同步。
        mirror_sid = _create(self.store, "driver_mapping")
        with _raw_conn(self.database, isolation_level=None) as raw:
            raw.execute("DROP TRIGGER stage_tasks_delivery_update")
            raw.execute(
                "UPDATE delivery_states SET delivery_status = 'PENDING_PUBLISH' WHERE stage_task_id = ?",
                (mirror_sid,),
            )
        with self.assertRaises(ResumeStoreError) as mirror_error:
            self.store.retire_unfinished_task(mirror_sid)
        self.assertEqual(mirror_error.exception.reason_code, "delivery_state_conflict")

    def test_injected_midway_failure_rolls_back_all_rows_and_tombstone(self):
        sid = _create(self.store, "cable_loss")
        _commit(self.store, sid, "cable_loss")
        before_tasks = _stage_snapshot(self.database, sid)
        before_tombstones = self._tombstone_rows()

        # 在 12 张目标行 DELETE 已执行后、墓碑 INSERT 前注入故障 → 整体回滚。
        with patch.object(
            self.store,
            "_compute_audit_digest",
            side_effect=sqlite3.OperationalError("injected tombstone audit failure"),
        ):
            with self.assertRaises(ResumeStoreError) as caught_inject:
                self.store.retire_unfinished_task(sid)
        self.assertTrue(caught_inject.exception.reason_code)
        self.assertIsInstance(
            caught_inject.exception.__cause__, sqlite3.OperationalError
        )

        self.assertEqual(_stage_snapshot(self.database, sid), before_tasks)
        self.assertEqual(self._tombstone_rows(), before_tombstones)

    def test_service_delete_maps_store_errors_and_preserves_active_attempt(self):
        from application.dto.resume import DeleteResumeTaskRequest
        from application.resume.management_service import (
            ResumeManagementError,
            ResumeManagementService,
        )
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership

        sid = _create(self.store, "cable_loss")
        self.store.save_attempt(
            sid,
            AttemptRecord(
                stage_task_id=sid,
                attempt_id=1,
                started_at=ROUND_STARTED,
                ended_at=None,
                outcome=AttemptOutcome.ACTIVE,
            ),
        )
        management = ResumeManagementService(
            self.store,
            ownership=ResumeSessionOwnership(self.directory),
            run_repository=_delete_test_run_repository(self.directory, self.database),
            resume_store_factory=lambda p: self.store,
        )
        # b 已改非重入会话守卫：此处当前线程未持会话锁故进入守卫，管理服务不自行
        # 重整 ACTIVE，由原语拒绝 active_attempt_unresolved 并转为 ResumeManagementError。
        with self.assertRaises(ResumeManagementError) as caught:
            management.delete_task(DeleteResumeTaskRequest(stage_task_id=sid))
        self.assertEqual(caught.exception.reason_code, "active_attempt_unresolved")
        self.assertIs(
            self.store.load_task(sid).attempts[0].outcome, AttemptOutcome.ACTIVE
        )


class CloseStaleActiveAttemptsTests(unittest.TestCase):
    """S1.4b ``close_stale_active_attempts`` 单事务原子尝试重整原语。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.directory = Path(self._directory.name)
        self.database = self.directory / "resume.sqlite3"
        self.store = SqliteResumeStore(
            self.database,
            journal_mode="WAL",
            synchronous="FULL",
        )

    @staticmethod
    def _active(stage_task_id, attempt_id=1, started_at=ROUND_STARTED):
        return AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started_at,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )

    def test_single_transaction_scopes_to_run_and_optional_stage(self):
        cable = _create(self.store, "cable_loss")
        amp = _create(self.store, "amplifier")
        other = _create(
            self.store,
            "cable_loss",
            run_id="20261223T010299Z_otherrun",
        )
        for sid in (cable, amp, other):
            self.store.save_attempt(sid, self._active(sid, 1))
        _commit(self.store, cable, "cable_loss", frequency=1.0)
        _commit(self.store, other, "cable_loss", frequency=2.0)
        # 加一个历史已结束 STOPPED 尝试与恢复行，确认不被改写。
        stopped_interruption = InterruptionRecord(
            stage_task_id=cable,
            attempt_id=2,
            started_at="2026-12-23T01:03:00Z",
            interrupted_at="2026-12-23T01:04:00Z",
            time_known=True,
            reason_known=True,
            kind=InterruptionKind.MANUAL_STOP,
            abnormal=False,
        )
        self.store.save_attempt(
            cable,
            AttemptRecord(
                stage_task_id=cable,
                attempt_id=2,
                started_at="2026-12-23T01:03:00Z",
                ended_at="2026-12-23T01:04:00Z",
                outcome=AttemptOutcome.STOPPED,
                interruption=stopped_interruption,
            ),
        )
        start_pos = ResumeStartPosition(
            stage_task_id=cable,
            stage="cable_loss",
            scan_round=2,
            path="path1",
            frequency_ghz=2.0,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        self.store.save_recovery(
            cable,
            RecoveryRecord(
                stage_task_id=cable,
                attempt_id=1,
                resumed_at="2026-12-23T01:05:00Z",
                start_position=start_pos,
                explicit_continue=True,
                safety_check_id="chk-prior",
            ),
        )
        before_cable = _stage_snapshot(self.database, cable)
        before_amp = _stage_snapshot(self.database, amp)
        before_other = _stage_snapshot(self.database, other)

        # 1) 指定阶段：只关闭 cable 的 ACTIVE 尝试，amp/other 的 ACTIVE 不动。
        closed = self.store.close_stale_active_attempts(RUN_ID, stage_task_id=cable)
        self.assertEqual(len(closed), 1)
        cable_attempts = self.store.load_task(cable).attempts
        self.assertEqual(len(cable_attempts), 2)  # 不新增尝试行，原地更新 ACTIVE 行
        by_id = {a.attempt_id: a for a in cable_attempts}
        rec1 = by_id[1]
        self.assertIs(rec1.outcome, AttemptOutcome.INTERRUPTED)
        self.assertIsNone(rec1.ended_at)
        self.assertEqual(rec1.started_at, ROUND_STARTED)
        interruption = rec1.interruption
        self.assertIsNotNone(interruption)
        self.assertIsNone(interruption.interrupted_at)
        self.assertFalse(interruption.time_known)
        self.assertFalse(interruption.reason_known)
        self.assertIsNone(interruption.kind)
        self.assertTrue(interruption.abnormal)
        self.assertIsNotNone(interruption.recovery_position)
        self.assertEqual(
            interruption.recovery_position,
            self.store.read_progress(cable).last_committed,
        )
        self.assertEqual(interruption.recovery_position.valid_points, 1)
        self.assertEqual(by_id[2].outcome, AttemptOutcome.STOPPED)
        self.assertEqual(by_id[2].interruption, stopped_interruption)
        # 已结束尝试行、点/进度/标记/冻结正文/恢复行完全不变。
        after_cable = _stage_snapshot(self.database, cable)
        for table in (
            "points",
            "progress_snapshots",
            "completion_markers",
            "recoveries",
            "frozen_documents",
            "delivery_states",
        ):
            self.assertEqual(after_cable[table], before_cable[table], table)
        # 已结束的 attempt_id=2 行未被修改。
        row2_before = [r for r in before_cable["attempts"] if r["attempt_id"] == 2]
        row2_after = [r for r in after_cable["attempts"] if r["attempt_id"] == 2]
        self.assertEqual(row2_before, row2_after)

        # 幂等：再次调用返回空元组，行内容不再变化。
        self.assertEqual(
            self.store.close_stale_active_attempts(RUN_ID, stage_task_id=cable),
            (),
        )
        self.assertEqual(_stage_snapshot(self.database, cable), after_cable)

        # 2) 整容器：只关闭本容器剩余 ACTIVE（amp），不触碰其它 run_id 的 ACTIVE（other）。
        closed_all = self.store.close_stale_active_attempts(RUN_ID)
        self.assertEqual([r.stage_task_id for r in closed_all], [amp])
        self.assertIs(
            self.store.load_task(amp).attempts[-1].outcome,
            AttemptOutcome.INTERRUPTED,
        )
        self.assertEqual(_stage_snapshot(self.database, other), before_other)
        self.assertEqual(before_amp["attempts"][0]["outcome"], "active")

    def test_container_mismatch_and_invalid_run_id_rejected_without_writes(self):
        cable = _create(self.store, "cable_loss")
        other = _create(
            self.store,
            "cable_loss",
            run_id="20261223T010298Z_otherrun2",
        )
        for sid in (cable, other):
            self.store.save_attempt(sid, self._active(sid, 1))
        before_cable = _stage_snapshot(self.database, cable)
        before_other = _stage_snapshot(self.database, other)

        with self.assertRaises(ResumeStoreError) as mismatch:
            self.store.close_stale_active_attempts(RUN_ID, stage_task_id=other)
        self.assertEqual(
            mismatch.exception.reason_code, "stage_task_container_mismatch"
        )
        with self.assertRaises(ResumeStoreError):
            self.store.close_stale_active_attempts("bad run:id")
        self.assertEqual(_stage_snapshot(self.database, cable), before_cable)
        self.assertEqual(_stage_snapshot(self.database, other), before_other)

    def test_midway_failure_rolls_back_whole_batch_no_partial_close(self):
        cable = _create(self.store, "cable_loss")
        amp = _create(self.store, "amplifier")
        for sid in (cable, amp):
            self.store.save_attempt(sid, self._active(sid, 1))
            _commit(self.store, sid, sid.split(":", 1)[1], frequency=1.0)
        before_cable = _stage_snapshot(self.database, cable)
        before_amp = _stage_snapshot(self.database, amp)

        real_save_row = self.store._save_attempt_row
        calls = {"n": 0}

        def fail_on_second(connection, stage_task_id, attempt):
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("injected stale-attempt failure")
            return real_save_row(connection, stage_task_id, attempt)

        with patch.object(self.store, "_save_attempt_row", side_effect=fail_on_second):
            with self.assertRaises(ResumeStoreError) as caught:
                self.store.close_stale_active_attempts(RUN_ID)
        self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)
        self.assertEqual(calls["n"], 2, "确在第二阶段写入时注入失败（证明跨阶段回滚）")
        self.assertEqual(_stage_snapshot(self.database, cable), before_cable)
        self.assertEqual(_stage_snapshot(self.database, amp), before_amp)

    def test_does_not_call_public_save_attempt_and_no_nested_transaction(self):
        cable = _create(self.store, "cable_loss")
        self.store.save_attempt(cable, self._active(cable, 1))
        with patch.object(
            self.store,
            "save_attempt",
            side_effect=AssertionError("不得循环调用公开 save_attempt"),
        ):
            closed = self.store.close_stale_active_attempts(RUN_ID)
        self.assertEqual(len(closed), 1)
        self.assertIs(
            self.store.load_task(cable).attempts[0].outcome,
            AttemptOutcome.INTERRUPTED,
        )


class _ConnectionMethodProxy:
    """仅包装 ``execute`` 与上下文管理的连接代理，其余属性委托底层连接。"""

    def __init__(self, connection, execute_fn):
        self._connection = connection
        self._execute = execute_fn

    def execute(self, sql, *args, **kwargs):
        return self._execute(sql, *args, **kwargs)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._connection.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._connection, name)


class ResumeSchemaV2AndVersionGateTests(unittest.TestCase):
    """S1.4a ②③④ 版本写前拒绝、只读预检顺序、防路径变化与 v1 只读兼容。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def _make_fixture(
        self,
        version_mode,
        *,
        journal_mode="DELETE",
        with_wal=False,
        name=None,
        include_completed_round=False,
    ):
        sub = self.root / (name or f"{version_mode}-{journal_mode}-{with_wal}")
        sub.mkdir(parents=True, exist_ok=True)
        db = sub / "resume.sqlite3"
        conn = sqlite3.connect(str(db), isolation_level=None)
        try:
            mode = conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0]
            assert str(mode).upper() == journal_mode
            for statement in resume_schema.SCHEMA_STATEMENTS:
                sql = str(statement)
                if f"CREATE TABLE IF NOT EXISTS {resume_schema.RETIRED_STAGE_TASKS_TABLE}" in sql:
                    continue
                conn.execute(sql)
            conn.execute("BEGIN IMMEDIATE")
            if version_mode == "v1":
                conn.execute(
                    f"INSERT INTO {resume_schema.RESUME_META_TABLE} (key, value) VALUES ('schema_version', '1')"
                )
            elif version_mode == "v2":
                conn.execute(
                    f"INSERT INTO {resume_schema.RESUME_META_TABLE} (key, value) VALUES ('schema_version', '2')"
                )
            elif version_mode == "v99":
                conn.execute(
                    f"INSERT INTO {resume_schema.RESUME_META_TABLE} (key, value) VALUES ('schema_version', '99')"
                )
            elif version_mode == "blank":
                conn.execute(
                    f"INSERT INTO {resume_schema.RESUME_META_TABLE} (key, value) VALUES ('schema_version', '   ')"
                )
            elif version_mode == "missing_key":
                # 非空库（有 12 表）但 resume_meta 缺 schema_version 键
                pass
            else:
                raise AssertionError(version_mode)
            conn.execute(
                """
                INSERT INTO stage_tasks (
                    stage_task_id, run_id, stage, created_at, measurement_type,
                    formal_result_schema_version, formal_result_status, delivery_status,
                    planned_frequencies_json, planned_paths_json, planned_target_inputs_json,
                    planned_power_points_json, planned_points_total
                ) VALUES (?, ?, 'cable_loss', ?, 'cable_loss', '1.0', 'completed', 'MEASURING',
                          '[1.0,2.0]', '["path1","path2"]', '[]', '[]', 4)
                """,
                (f"{RUN_ID}:cable_loss", RUN_ID, CREATED_AT),
            )
            body = b'{"fixture":"frozen-config"}'
            conn.execute(
                """
                INSERT INTO frozen_documents (
                    stage_task_id, kind, schema_version, sha256, byte_size, source_path, body, created_at
                ) VALUES (?, 'config', 'stage-config/1.0', ?, ?, NULL, ?, ?)
                """,
                (f"{RUN_ID}:cable_loss", hashlib.sha256(body).hexdigest(), len(body), body, CREATED_AT),
            )
            conn.execute(
                "INSERT INTO progress_snapshots (stage_task_id, scan_round, planned_points_total, committed_valid_points, updated_at) "
                "VALUES (?, 1, 4, 0, ?)",
                (f"{RUN_ID}:cable_loss", CREATED_AT),
            )
            conn.execute(
                "INSERT INTO completion_markers (stage_task_id, scan_round, completed_paths_json, completed_path_frequencies_json, completed_frequencies_json, completed_target_points_json, updated_at) "
                "VALUES (?, 1, '[]', '[]', '[]', '[]', ?)",
                (f"{RUN_ID}:cable_loss", CREATED_AT),
            )
            if include_completed_round:
                conn.execute(
                    "INSERT INTO scan_rounds (stage_task_id, scan_round, status, started_at, ended_at, protection_triggered) "
                    "VALUES (?, 1, 'completed', ?, ?, 0)",
                    (f"{RUN_ID}:cable_loss", ROUND_STARTED, "2026-12-23T01:05:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

        if journal_mode == "WAL" and with_wal:
            # 子进程写 WAL 帧后硬退出，确保已提交 WAL 帧未被 checkpoint 删除。
            import subprocess
            import sys

            code = (
                "import sqlite3, os, sys; "
                "c = sqlite3.connect(sys.argv[1], isolation_level=None); "
                "c.execute('PRAGMA journal_mode=WAL'); "
                "c.execute('PRAGMA synchronous=FULL'); "
                "c.execute('BEGIN IMMEDIATE'); "
                "c.execute('INSERT INTO completion_markers (stage_task_id, scan_round, completed_paths_json, completed_path_frequencies_json, completed_frequencies_json, completed_target_points_json, updated_at) VALUES (?, 77, ?, ?, ?, ?, ?)', "
                "(sys.argv[2], '[]', '[]', '[]', '[]', '2026-12-23T01:02:03Z')); "
                "c.execute('COMMIT'); "
                "os._exit(0)"
            )
            proc = subprocess.run([sys.executable, "-c", code, str(db), f"{RUN_ID}:cable_loss"], check=False)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(Path(f"{db}-wal").is_file())
            self.assertGreater(Path(f"{db}-wal").stat().st_size, 0)
            # 主库确保包含 resume_meta 页（前面已 checkpoint 过建表与版本），WAL 含后续已提交事务。
        return db

    def test_schema_v2_constants_tombstone_shape_no_fk_and_table_set(self):
        self.assertEqual(resume_schema.RESUME_SCHEMA_VERSION, "3")
        from domain.resume.models import TASK_SCOPED_TABLES

        self.assertEqual(len(TASK_SCOPED_TABLES), 12)
        self.assertNotIn("retired_stage_task_ids", TASK_SCOPED_TABLES)
        self.assertEqual(
            resume_schema.expected_table_names(),
            ("resume_meta", *TASK_SCOPED_TABLES, "retired_stage_task_ids"),
        )
        db = self.root / "empty" / "resume.sqlite3"
        db.parent.mkdir()
        store = SqliteResumeStore.for_production(str(db))
        self.assertTrue(db.is_file())
        self.assertEqual(resume_storage_policy_journal_mode(db), "wal")
        self.assertEqual(resume_storage_policy_sync_mode(db, store), 2)  # PRAGMA synchronous FULL=2

        with _raw_conn(db) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(resume_schema.detect_schema_version(conn), "3")
            for name in resume_schema.expected_table_names():
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
                ).fetchone()
                self.assertIsNotNone(row, f"缺少表 {name}")
            cols = [row["name"] for row in conn.execute("PRAGMA table_info(retired_stage_task_ids)")]
            self.assertEqual(
                cols,
                [
                    "stage_task_id",
                    "run_id",
                    "stage",
                    "original_created_at",
                    "retired_at",
                    "delete_operation_id",
                    "reason_code",
                    "audit_digest",
                ],
            )
            fks = conn.execute("PRAGMA foreign_key_list(retired_stage_task_ids)").fetchall()
            self.assertEqual(len(fks), 0)
            unique_indexes = [
                idx for idx in conn.execute("PRAGMA index_list(retired_stage_task_ids)")
                if int(idx[2]) == 1
            ]
            unique_cols = [
                tuple(
                    r[2]
                    for r in conn.execute(f"PRAGMA index_info({idx[1]})").fetchall()
                )
                for idx in unique_indexes
            ]
            self.assertIn(("run_id", "stage"), unique_cols)
            # 无外键、无 FK REFERENCES 文本
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
            ).fetchone()[0]
            self.assertNotIn("REFERENCES", ddl.upper())
            self.assertNotIn("FOREIGN KEY", ddl.upper())
            # stage_tasks 原有外键未被破坏；状态/意图表未改
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM stage_tasks").fetchone()[0], 0
            )

        # create_resume_schema 直接对非空 v1 库抛 ResumeSchemaError 且不建墓碑表/不改版本
        v1_db = self._make_fixture("v1", journal_mode="DELETE", name="create-schema-v1")
        with _raw_conn(v1_db, isolation_level=None) as raw:
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught:
                resume_schema.create_resume_schema(raw)
            self.assertEqual(caught.exception.reason_code, "version_unsupported")
            self.assertEqual(resume_schema.detect_schema_version(raw), "1")
            has_tomb = raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
            ).fetchone()
            self.assertIsNone(has_tomb)

        # ensure_resume_schema 缺墓碑表也严格拒绝；ensure_read_compatible 对 v1 放行
        with _raw_conn(v1_db, isolation_level=None) as raw:
            with self.assertRaises(resume_schema.ResumeSchemaError):
                resume_schema.ensure_resume_schema(raw)
            resume_schema.ensure_read_compatible_resume_schema(raw)

    def test_non_current_write_open_rejected_before_any_write_or_journal_change(self):
        """无 keeper 冷/热 WAL 与 DELETE 非当前版本写构造拒绝（第二次批准修订 ③/④ 口径）。

        每个构造入口用独立全新无 keeper 夹具：主库与既有 -wal 字节/SHA-256 完全不变，
        零写连接/零写 PRAGMA/DDL/日志模式切换；冷 WAL 仅允许 SQLite 自建 0 字节 -wal
        及创建或更新 -shm，其余目录项与字节完全不变。
        """
        shm_observations = []
        for version_mode in ("v1", "v2", "v99", "missing_key", "blank"):
            expected_reason = (
                "schema_version_missing"
                if version_mode in ("missing_key", "blank")
                else "version_unsupported"
            )
            for journal_mode in ("DELETE", "WAL"):
                for with_wal in ((False, True) if journal_mode == "WAL" else (False,)):
                    ctor_specs = (
                        ("for_production", lambda p: SqliteResumeStore.for_production(str(p), read_only=False)),
                        ("cs_true_WAL", lambda p: SqliteResumeStore(str(p), read_only=False, create_schema=True, journal_mode="WAL")),
                        ("cs_true_DELETE", lambda p: SqliteResumeStore(str(p), read_only=False, create_schema=True, journal_mode="DELETE")),
                        ("cs_false_WAL", lambda p: SqliteResumeStore(str(p), read_only=False, create_schema=False, journal_mode="WAL")),
                        ("cs_false_DELETE", lambda p: SqliteResumeStore(str(p), read_only=False, create_schema=False, journal_mode="DELETE")),
                    )
                    for ctor_name, make_factory in ctor_specs:
                        with self.subTest(
                            version=version_mode,
                            journal=journal_mode,
                            wal=with_wal,
                            ctor=ctor_name,
                        ):
                            case_name = f"cold-{version_mode}-{journal_mode}-{with_wal}-{ctor_name}"
                            db = self._make_fixture(
                                version_mode,
                                journal_mode=journal_mode,
                                with_wal=with_wal,
                                name=case_name,
                            )
                            sub = db.parent
                            wal_path = Path(f"{db}-wal")
                            shm_path = Path(f"{db}-shm")
                            self.assertFalse(wal_path.exists() and not with_wal, "冷夹具不得预置 -wal")

                            before_main = db.read_bytes()
                            before_main_sha = hashlib.sha256(before_main).hexdigest()
                            before_wal_bytes = (
                                wal_path.read_bytes() if wal_path.exists() else None
                            )
                            before_wal_sha = (
                                hashlib.sha256(before_wal_bytes).hexdigest()
                                if before_wal_bytes is not None
                                else None
                            )
                            before_other = {
                                p.name: _sha256_file(p)
                                for p in sub.iterdir()
                                if p.name not in (db.name, wal_path.name, shm_path.name)
                            }
                            before_shm_size = (
                                shm_path.stat().st_size if shm_path.exists() else None
                            )

                            connect_calls: list[tuple[tuple, dict]] = []
                            trace_sqls: list[str] = []
                            real_connect = sqlite3.connect

                            def recording_connect(*args, **kwargs):
                                connect_calls.append((args, kwargs))
                                conn = real_connect(*args, **kwargs)
                                conn.set_trace_callback(trace_sqls.append)
                                return conn

                            with patch(
                                "infrastructure.persistence.sqlite_resume_store.sqlite3.connect",
                                side_effect=recording_connect,
                            ), patch.object(
                                SqliteResumeStore, "_apply_journal_mode", autospec=True
                            ) as journal_spy, patch.object(
                                SqliteResumeStore, "_open_rw_connection", autospec=True
                            ) as rw_spy:
                                # 统一在构造调用处断言抛错，且预检拒绝前不得开写连接。
                                with self.assertRaises(resume_schema.ResumeSchemaError) as caught:
                                    make_factory(db)

                            self.assertEqual(caught.exception.reason_code, expected_reason)
                            journal_spy.assert_not_called()
                            rw_spy.assert_not_called()

                            # 预检期间只开过 mode=ro + uri=True 连接（零写连接打开）
                            self.assertTrue(connect_calls, "必须存在 mode=ro 预检连接")
                            for args, kwargs in connect_calls:
                                self.assertTrue(kwargs.get("uri"), f"非 URI 连接: {args}")
                                uri_text = str(args[0])
                                self.assertIn("mode=ro", uri_text)
                                self.assertNotIn("mode=rw", uri_text)
                                self.assertNotIn("mode=rwc", uri_text)
                                self.assertNotIn("immutable", uri_text.lower())
                            for sql in trace_sqls:
                                up = sql.upper().lstrip()
                                self.assertFalse(
                                    up.startswith((
                                        "INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP",
                                        "BEGIN IMMEDIATE", "COMMIT", "ROLLBACK",
                                    )),
                                    f"预检不得执行写 SQL/事务: {sql}",
                                )
                                if up.startswith("PRAGMA"):
                                    self.assertNotIn("SYNCHRONOUS", up)
                                    self.assertNotIn("JOURNAL_MODE", up)

                            # 主库与既有 -wal 字节/SHA-256 完全相等
                            self.assertEqual(db.read_bytes(), before_main)
                            self.assertEqual(_sha256_file(db), before_main_sha)
                            if before_wal_bytes is not None:
                                self.assertTrue(wal_path.is_file(), "既有 -wal 被删除")
                                self.assertEqual(wal_path.read_bytes(), before_wal_bytes)
                                self.assertEqual(_sha256_file(wal_path), before_wal_sha)
                                self.assertGreater(len(before_wal_bytes), 0)
                            elif journal_mode == "WAL":
                                # 冷 WAL 仅允许 SQLite 初始化 0 字节 -wal
                                if wal_path.exists():
                                    self.assertEqual(
                                        wal_path.stat().st_size, 0,
                                        "冷 WAL 只允许 0 字节 -wal，不得写 WAL 帧",
                                    )
                            else:
                                # DELETE 模式库即便传 journal_mode="WAL" 也绝不新增 -wal
                                self.assertFalse(wal_path.exists(), "DELETE 模式库被切出 -wal")

                            # 除 -wal/-shm 外的其余目录项名称与内容完全不变
                            after_other = {
                                p.name: _sha256_file(p)
                                for p in sub.iterdir()
                                if p.name not in (db.name, wal_path.name, shm_path.name)
                            }
                            self.assertEqual(after_other, before_other)

                            # 辅助文件 -shm 存在性与大小记录（允许创建或更新）
                            after_shm_size = (
                                shm_path.stat().st_size if shm_path.exists() else None
                            )
                            shm_observations.append({
                                "case": case_name,
                                "before_size": before_shm_size,
                                "after_size": after_shm_size,
                            })

                            # 通过 mode=ro 只读查询核实磁盘文件头 journal_mode 未被切换
                            with closing(
                                sqlite3.connect(
                                    f"{db.resolve().as_uri()}?mode=ro",
                                    uri=True,
                                    isolation_level=None,
                                )
                            ) as ro_check:
                                ro_check.execute("PRAGMA query_only = ON")
                                current_jm = str(
                                    ro_check.execute("PRAGMA journal_mode").fetchone()[0]
                                ).lower()
                            self.assertEqual(current_jm, journal_mode.lower())

    def test_ro_precheck_and_query_only_precede_apply_journal_mode_and_write_connect(self):
        for version_mode, expected_reason in (
            ("v1", "version_unsupported"),
            ("v99", "version_unsupported"),
            ("missing_key", "schema_version_missing"),
            ("blank", "schema_version_missing"),
        ):
            db = self._make_fixture(version_mode, journal_mode="DELETE", name=f"order-{version_mode}")
            trace_calls: list[list[str]] = []
            real_connect = sqlite3.connect

            def traced_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                statements: list[str] = []
                trace_calls.append(statements)
                conn.set_trace_callback(statements.append)
                return conn

            with patch("infrastructure.persistence.sqlite_resume_store.sqlite3.connect", side_effect=traced_connect):
                with patch.object(SqliteResumeStore, "_apply_journal_mode", wraps=SqliteResumeStore._apply_journal_mode) as journal_spy:
                    with patch.object(SqliteResumeStore, "_connect", autospec=True) as connect_spy:
                        with self.assertRaises(resume_schema.ResumeSchemaError) as caught:
                            SqliteResumeStore(
                                db, read_only=False, create_schema=True, journal_mode="WAL"
                            )
                        self.assertEqual(caught.exception.reason_code, expected_reason)
                        journal_spy.assert_not_called()
                        self.assertFalse(
                            [c for c in connect_spy.call_args_list if c.kwargs.get("write") is True],
                            f"版本不符时不得调用写 _connect: {connect_spy.call_args_list}",
                        )

            self.assertTrue(trace_calls, "必须有 mode=ro 预检连接")
            # 直接断言第一次连接 SQL 序列：query_only=ON 先于版本 SELECT，且全是只读语句。
            first_sqls = trace_calls[0]
            self.assertIn("PRAGMA query_only = ON", first_sqls)
            query_index = first_sqls.index("PRAGMA query_only = ON")
            select_indexes = [
                i for i, sql in enumerate(first_sqls) if sql.upper().startswith("SELECT")
            ]
            self.assertTrue(select_indexes)
            self.assertLess(query_index, select_indexes[0])
            for sql in first_sqls:
                upper = sql.upper().lstrip()
                self.assertFalse(
                    upper.startswith((
                        "INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP",
                        "BEGIN IMMEDIATE", "COMMIT", "ROLLBACK",
                    )),
                    f"只读预检不允许执行写/事务语句: {sql}",
                )
                if upper.startswith("PRAGMA"):
                    self.assertIn("PRAGMA QUERY_ONLY = ON", upper)
            self.assertNotIn("immutable=1", str(trace_calls).lower())

    def test_precheck_records_mode_ro_uri_and_query_only_before_reads(self):
        db = self._make_fixture("v1", journal_mode="DELETE", name="uri-check")
        connect_args: list[tuple[tuple, dict]] = []
        real_connect = sqlite3.connect

        def recording_connect(*args, **kwargs):
            connect_args.append((args, kwargs))
            return real_connect(*args, **kwargs)

        with patch("infrastructure.persistence.sqlite_resume_store.sqlite3.connect", side_effect=recording_connect):
            with self.assertRaises(resume_schema.ResumeSchemaError):
                SqliteResumeStore(db, read_only=False, create_schema=True, journal_mode="WAL")
        self.assertTrue(connect_args)
        args, kwargs = connect_args[0]
        self.assertTrue(kwargs.get("uri"))
        self.assertIn("mode=ro", str(args[0]))
        self.assertNotIn("immutable", str(args[0]).lower())

    def test_path_replacement_and_symlink_between_precheck_and_write_rejected(self):
        # 1) 非空合规 v2 库：预检后替换 inode（删旧建新）→ 拒写且不改新文件
        db = self.root / "swap" / "resume.sqlite3"
        db.parent.mkdir()
        SqliteResumeStore(db, journal_mode="WAL", synchronous="FULL")

        original_precheck = SqliteResumeStore._precheck_for_write
        replacement_fixture = self.root / "swap" / "replacement-fixture.sqlite3"
        SqliteResumeStore(replacement_fixture, journal_mode="DELETE")

        replaced_bytes_before: bytes | None = None
        swapped = {"done": False}

        def capture_and_check(self_store, *, create_schema):
            nonlocal replaced_bytes_before
            result = original_precheck(self_store, create_schema=create_schema)
            if self_store._path.resolve() == db.resolve() and not swapped["done"]:
                swapped["done"] = True
                os.replace(replacement_fixture, result[0])
            replaced_bytes_before = result[0].read_bytes()
            return result

        with patch.object(SqliteResumeStore, "_precheck_for_write", new=capture_and_check):
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught:
                SqliteResumeStore(db, read_only=False, create_schema=False, journal_mode="DELETE")
            self.assertEqual(caught.exception.reason_code, "path_identity_changed")
        self.assertIsNotNone(replaced_bytes_before)
        self.assertEqual(db.read_bytes(), replaced_bytes_before)

        # 2) 模拟同一 inode 的 st_size/st_mtime_ns 指纹漂移（预检后写外部字节）
        db2 = self.root / "mutate" / "resume.sqlite3"
        db2.parent.mkdir()
        SqliteResumeStore(db2, journal_mode="DELETE")
        real_p = SqliteResumeStore._precheck_for_write

        def mutate_precheck(self_store, *, create_schema):
            result = real_p(self_store, create_schema=create_schema)
            Path(result[0]).write_bytes(Path(result[0]).read_bytes() + b"x" * 128)
            return result

        before_mut = None

        def mutate_capture(self_store, *, create_schema):
            nonlocal before_mut
            r = mutate_precheck(self_store, create_schema=create_schema)
            before_mut = Path(r[0]).read_bytes()
            return r

        with patch.object(SqliteResumeStore, "_precheck_for_write", new=mutate_capture):
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught2:
                SqliteResumeStore(db2, read_only=False, create_schema=False, journal_mode="DELETE")
            self.assertEqual(caught2.exception.reason_code, "path_identity_changed")
        self.assertEqual(db2.read_bytes(), before_mut)

        # 3) self._path.is_symlink() 时直接拒绝（不跟随链接写目标）
        real_target = self.root / "real-target" / "resume.sqlite3"
        real_target.parent.mkdir()
        SqliteResumeStore(real_target, journal_mode="DELETE")
        before_target = real_target.read_bytes()
        link_path = self.root / "link-resume.sqlite3"
        link_created = False
        try:
            link_path.symlink_to(real_target)
            link_created = True
        except OSError:
            link_created = False
        if link_created:
            with self.assertRaises(resume_schema.ResumeSchemaError) as link_err:
                SqliteResumeStore(link_path, read_only=False, create_schema=True, journal_mode="WAL")
            self.assertEqual(link_err.exception.reason_code, "path_identity_changed")
        else:
            # Windows 无符号链接权限时以路径级 is_symlink 桩等价验证同一拒绝分支，不 skip。
            real_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == link_path else real_is_symlink(p),
            ):
                with self.assertRaises(resume_schema.ResumeSchemaError) as link_err:
                    SqliteResumeStore(
                        link_path, read_only=False, create_schema=True, journal_mode="WAL"
                    )
                self.assertEqual(link_err.exception.reason_code, "path_identity_changed")
        self.assertEqual(real_target.read_bytes(), before_target)

    def test_new_and_zero_byte_empty_database_branches(self):
        # 不存在路径 create_schema=True：建 v2+墓碑表且生产 journal_mode 生效
        new_db = self.root / "new" / "resume.sqlite3"
        new_db.parent.mkdir()
        s = SqliteResumeStore.for_production(str(new_db))
        self.assertTrue(new_db.is_file())
        self.assertEqual(resume_storage_policy_journal_mode(new_db), "wal")
        with _raw_conn(new_db) as c:
            self.assertEqual(resume_schema.detect_schema_version(c), "3")
            self.assertIsNotNone(
                c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
                ).fetchone()
            )
        self.assertIsNotNone(s)

        # 不存在路径 create_schema=False：抛错且不创建文件
        missing_db = self.root / "missing-no-create.sqlite3"
        with self.assertRaises((ResumeStoreError, FileNotFoundError)):
            SqliteResumeStore(missing_db, read_only=False, create_schema=False)
        self.assertFalse(missing_db.exists())

        # 已存在 0 字节文件：create_schema=True 且 mode=ro 核实无用户表 → 建 v2
        zero_db = self.root / "zero" / "resume.sqlite3"
        zero_db.parent.mkdir()
        zero_db.write_bytes(b"")
        SqliteResumeStore(zero_db, read_only=False, create_schema=True, journal_mode="WAL")
        with _raw_conn(zero_db) as c:
            self.assertEqual(resume_schema.detect_schema_version(c), "3")

        # 已存在 0 字节文件 create_schema=False → 拒且不写（仍 0 字节）
        zero2 = self.root / "zero-no-create" / "resume.sqlite3"
        zero2.parent.mkdir()
        zero2.write_bytes(b"")
        before_entries = _directory_snapshot(zero2.parent)
        with self.assertRaises(resume_schema.ResumeSchemaError):
            SqliteResumeStore(zero2, read_only=False, create_schema=False)
        self.assertEqual(_directory_snapshot(zero2.parent), before_entries)

        # 非空非 SQLite 损坏文件 → ResumeSchemaError 保留字节
        bad_db = self.root / "corrupt" / "resume.sqlite3"
        bad_db.parent.mkdir()
        bad_db.write_bytes(b"THIS IS NOT A SQLITE DATABASE" + b"\x00" * 200)
        before_bad = bad_db.read_bytes()
        with self.assertRaises(resume_schema.ResumeSchemaError):
            SqliteResumeStore(bad_db, read_only=False, create_schema=True, journal_mode="WAL")
        self.assertEqual(bad_db.read_bytes(), before_bad)

        # 0 字节库文件其实写入了非空垃圾字节不可属于 0 字节；构造 WAL 含 schema_version='1' 而主库 0 字节罕见场景：
        # 非空库缺版本元数据走 v1 缺版本夹具已覆盖；验证含用户表但非 0 字节缺元数据表分支：
        nometa_db = self.root / "no-meta-table" / "resume.sqlite3"
        nometa_db.parent.mkdir()
        with _raw_conn(nometa_db, isolation_level=None) as c:
            c.execute("CREATE TABLE business_data (x INTEGER)")
            c.execute("INSERT INTO business_data VALUES (1)")
        before_nometa = nometa_db.read_bytes()
        before_nometa_dir = _directory_snapshot(nometa_db.parent)
        with self.assertRaises(resume_schema.ResumeSchemaError) as nm_err:
            SqliteResumeStore(nometa_db, read_only=False, create_schema=True, journal_mode="WAL")
        self.assertEqual(nm_err.exception.reason_code, "schema_version_missing")
        self.assertEqual(nometa_db.read_bytes(), before_nometa)
        self.assertEqual(_directory_snapshot(nometa_db.parent), before_nometa_dir)

    def test_post_construct_version_drift_pre_and_post_begin_gates(self):
        from domain.resume.models import AttemptOutcome, AttemptRecord

        db = self.root / "drift" / "resume.sqlite3"
        db.parent.mkdir()
        store = SqliteResumeStore(
            db, create_schema=True, journal_mode="WAL", synchronous="FULL"
        )
        # 另构造 create_schema=False 的合规写实例（实例真实存在）
        write_store = SqliteResumeStore(
            db, create_schema=False, journal_mode="WAL", synchronous="FULL"
        )
        sid = _create(write_store, "cable_loss")
        before_snapshot = _stage_snapshot(db, sid)

        active_attempt = AttemptRecord(
            stage_task_id=sid,
            attempt_id=1,
            started_at=ROUND_STARTED,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )
        create_request = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create("20261223T010210Z_driftrun", "cable_loss"),
            grid=PlannedMeasurementGrid(
                stage_task_id=build_stage_task_id("20261223T010210Z_driftrun", "cable_loss"),
                stage="cable_loss",
                frequencies=(1.0,),
                paths=("path1",),
            ),
            created_at=CREATED_AT,
            frozen_documents=(
                _config_document(build_stage_task_id("20261223T010210Z_driftrun", "cable_loss")),
            ),
        )

        # A. 真实版本漂移（写 resume_meta 改成 '1' / '99'）：在事务外 synchronous 设置前拒绝
        for bad_version in ("1", "2", "99"):
            with self.subTest(drift_kind="real_version_change", bad_version=bad_version):
                # 先恢复版本为当前定版常量再改目标 bad_version
                with _raw_conn(db, isolation_level=None) as raw:
                    raw.execute(
                        "UPDATE resume_meta SET value=? WHERE key='schema_version'",
                        (resume_schema.RESUME_SCHEMA_VERSION,),
                    )
                    raw.execute(
                        "UPDATE resume_meta SET value=? WHERE key='schema_version'",
                        (bad_version,),
                    )
                real_open_rw = write_store._open_rw_connection
                sync_sqls: list[str] = []

                def make_conn_spy():
                    c = real_open_rw(db)
                    c.set_trace_callback(lambda s: sync_sqls.append(s))
                    return c

                with patch.object(write_store, "_open_rw_connection", side_effect=lambda p: make_conn_spy()):
                    for op_name, action, expected_exc in (
                        ("create_task", lambda: write_store.create_task(create_request), resume_schema.ResumeSchemaError),
                        ("save_attempt", lambda: write_store.save_attempt(sid, active_attempt), resume_schema.ResumeSchemaError),
                        ("retire_unfinished_task", lambda: write_store.retire_unfinished_task(sid), ResumeStoreError),
                    ):
                        with self.subTest(op=op_name):
                            with self.assertRaises(expected_exc) as caught:
                                action()
                            if expected_exc is ResumeStoreError:
                                self.assertEqual(caught.exception.reason_code, "schema_version_unsupported")
                # 所有 mode=rw 连接 trace 中均不得包含 synchronous（synchronous 设置前已拒）
                self.assertFalse(
                    [s for s in sync_sqls if "synchronous" in s.lower()],
                    f"真实版本漂移必须在设置 synchronous 前拒绝: {sync_sqls}",
                )
                # 恢复当前定版版本
                with _raw_conn(db, isolation_level=None) as raw:
                    raw.execute(
                        "UPDATE resume_meta SET value=? WHERE key='schema_version'",
                        (resume_schema.RESUME_SCHEMA_VERSION,),
                    )
                self.assertEqual(_stage_snapshot(db, sid), before_snapshot)
                with _raw_conn(db) as raw:
                    self.assertEqual(
                        raw.execute("SELECT COUNT(*) FROM retired_stage_task_ids").fetchone()[0],
                        0,
                    )

        # B. 仅在 BEGIN IMMEDIATE 后注入版本失配：在任何 DML/DDL 或 yield 前回滚
        for op_name, action, expected_exc in (
            ("create_task", lambda: write_store.create_task(create_request), resume_schema.ResumeSchemaError),
            ("save_attempt", lambda: write_store.save_attempt(sid, active_attempt), resume_schema.ResumeSchemaError),
            ("retire_unfinished_task", lambda: write_store.retire_unfinished_task(sid), ResumeStoreError),
        ):
            with self.subTest(drift_kind="after_begin_immediate", op=op_name):
                real_detect = resume_schema.detect_schema_version
                in_tx_calls = {"count": 0}

                def fake_detect(connection):
                    # 直接通过 connection.in_transaction 判定是否在 BEGIN IMMEDIATE 内
                    if getattr(connection, "in_transaction", False):
                        in_tx_calls["count"] += 1
                        return "99"
                    return real_detect(connection)

                dml_sqls: list[str] = []

                def spy_open_rw(p):
                    c = real_open_rw(p)
                    # 用 trace_callback 记录 BEGIN 后 yield 前的业务 SQL
                    after_begin = {"flag": False}
                    def on_trace(stmt):
                        up = stmt.upper().lstrip()
                        if up.startswith("BEGIN"):
                            after_begin["flag"] = True
                        elif after_begin["flag"] and up.startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")):
                            # 排除 _ensure_integrity 无 DML；仅记录业务写入
                            dml_sqls.append(stmt)
                    c.set_trace_callback(on_trace)
                    return c

                with patch("infrastructure.persistence.resume_schema.detect_schema_version", side_effect=fake_detect):
                    with patch.object(write_store, "_open_rw_connection", side_effect=spy_open_rw):
                        with self.assertRaises(expected_exc) as caught:
                            action()
                        self.assertGreaterEqual(in_tx_calls["count"], 1, "必须走到 BEGIN 后复核分支")
                        if expected_exc is ResumeStoreError:
                            self.assertEqual(caught.exception.reason_code, "schema_version_unsupported")
                self.assertEqual(dml_sqls, [], f"BEGIN 后版本失配不得执行 DML/DDL: {dml_sqls}")
                self.assertEqual(_stage_snapshot(db, sid), before_snapshot)
                with _raw_conn(db) as raw:
                    self.assertEqual(
                        raw.execute("SELECT COUNT(*) FROM retired_stage_task_ids").fetchone()[0],
                        0,
                    )

        # C. 真实 WAL 库验证事务外设置 synchronous=FULL 后事务内仍为 FULL(2)
        real_wal_db = self.root / "wal-full" / "resume.sqlite3"
        real_wal_db.parent.mkdir(parents=True, exist_ok=True)
        wal_store = SqliteResumeStore(
            real_wal_db,
            journal_mode="WAL",
            synchronous="FULL",
            busy_timeout_ms=250,
        )
        with wal_store._transaction() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertTrue(conn.in_transaction)

    def _crash_wal_commits(self, db: Path, statements: list[tuple[str, tuple]]) -> Path:
        """子进程在 WAL+FULL 下提交语句后 ``os._exit(23)``，留下未 checkpoint 热 WAL 帧。"""
        import subprocess
        import sys

        code = (
            "import json, os, sqlite3, sys; "
            "c = sqlite3.connect(sys.argv[1], isolation_level=None); "
            "c.execute('PRAGMA journal_mode=WAL'); "
            "c.execute('PRAGMA synchronous=FULL'); "
            "c.execute('BEGIN IMMEDIATE'); "
            "stmts = json.loads(sys.argv[2]); "
            "[c.execute(s, tuple(p)) for s, p in stmts]; "
            "c.execute('COMMIT'); "
            "os._exit(23)"
        )
        payload = json.dumps(
            [[sql, list(params)] for sql, params in statements], ensure_ascii=False
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code, str(db), payload], check=False
        )
        self.assertEqual(proc.returncode, 23)
        wal_path = Path(f"{db}-wal")
        self.assertTrue(wal_path.is_file())
        self.assertGreater(wal_path.stat().st_size, 0)
        return wal_path

    @contextmanager
    def _ro_uri_conn(self, db: Path):
        """仅用于核验现场文件的纯 ``mode=ro``+``query_only=ON`` 连接（不 checkpoint）。"""
        uri = f"{db.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            yield connection
        finally:
            connection.close()

    def test_v1_read_only_compatibility_and_unknown_v99_read_rejection(self):
        sid = f"{RUN_ID}:cable_loss"

        # A. DELETE 模式真实 v1：六个只读方法（含 read_formal_result_round）+ verify_integrity 可读
        db = self._make_fixture(
            "v1", journal_mode="DELETE", name="v1-ro", include_completed_round=True
        )
        before_main = db.read_bytes()
        before_dir = _directory_snapshot(db.parent)

        connect_calls: list[tuple[tuple, dict]] = []
        trace_sqls: list[str] = []
        real_connect = sqlite3.connect

        def recording_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(trace_sqls.append)
            return conn

        with patch(
            "infrastructure.persistence.sqlite_resume_store.sqlite3.connect",
            side_effect=recording_connect,
        ), patch(
            "infrastructure.persistence.resume_schema.ensure_resume_schema",
            wraps=resume_schema.ensure_resume_schema,
        ) as strict_gate_spy:
            # read_only=True 构造即使传入 journal_mode 参数也不得切日志模式
            ro = SqliteResumeStore(
                db, read_only=True, create_schema=False, journal_mode="WAL"
            )
            listed = ro.list_tasks()
            self.assertEqual([item.stage_task_id for item in listed], [sid])
            self.assertEqual(ro.load_task(sid).summary.stage_task_id, sid)
            self.assertEqual(ro.read_summary(sid).stage_task_id, sid)
            self.assertEqual(ro.read_progress(sid).planned_points_total, 4)
            rnd = ro.read_formal_result_round(sid)
            self.assertEqual(rnd.scan_round, 1)
            self.assertTrue(rnd.is_valid_completed)
            self.assertEqual(
                ro.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body,
                b'{"fixture":"frozen-config"}',
            )
            ro.verify_integrity()

            # 只读 store 的所有写调用在打开任何连接/写事务前抛 ResumeStoreError
            calls_before_writes = len(connect_calls)
            for write_call in (
                lambda: ro.retire_unfinished_task(sid),
                lambda: ro.close_stale_active_attempts(RUN_ID),
                lambda: ro.update_display_name(sid, "只读拒绝命名"),
                lambda: ro.create_task(CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(RUN_ID, "amplifier"),
                    grid=_grid(f"{RUN_ID}:amplifier", "amplifier"),
                    created_at=CREATED_AT,
                    frozen_documents=(_config_document(f"{RUN_ID}:amplifier"),),
                )),
                lambda: ro.save_attempt(
                    sid,
                    AttemptRecord(
                        stage_task_id=sid,
                        attempt_id=1,
                        started_at=ROUND_STARTED,
                        ended_at=None,
                        outcome=AttemptOutcome.ACTIVE,
                    ),
                ),
                lambda: _commit(ro, sid, "cable_loss"),
            ):
                with self.assertRaises(ResumeStoreError):
                    write_call()
            self.assertEqual(
                len(connect_calls), calls_before_writes,
                "只读写拒绝前不得再开新连接",
            )

        # 只读读取全部走 mode=ro URI、query_only=ON、未调强制当前版本写门禁
        self.assertTrue(connect_calls)
        for args, kwargs in connect_calls:
            self.assertTrue(kwargs.get("uri"))
            uri_text = str(args[0])
            self.assertTrue(uri_text.startswith("file:") and "mode=ro" in uri_text)
            self.assertNotIn("immutable", uri_text.lower())
        for sql in trace_sqls:
            up = sql.upper().lstrip()
            self.assertFalse(
                up.startswith((
                    "INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP",
                    "BEGIN IMMEDIATE", "PRAGMA JOURNAL_MODE", "PRAGMA SYNCHRONOUS",
                    "PRAGMA WAL_CHECKPOINT",
                )),
                f"只读链路出现写/模式切换 SQL: {sql}",
            )
        strict_gate_spy.assert_not_called()

        self.assertEqual(db.read_bytes(), before_main)
        self.assertEqual(_directory_snapshot(db.parent), before_dir)
        with self._ro_uri_conn(db) as raw:
            has_tomb = raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
            ).fetchone()
            self.assertIsNone(has_tomb, "v1 只读不得补建墓碑表")
            self.assertEqual(resume_schema.detect_schema_version(raw), "1")
            self.assertEqual(
                str(raw.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "delete"
            )
        self.assertEqual(db.read_bytes(), before_main)

        # B. 冷 clean WAL（无 keeper、无既有 -wal/-shm）v1 只读：主库字节不变，仅按 ③ 允许 SQLite 0 字节 -wal/-shm
        cold_wal = self._make_fixture(
            "v1", journal_mode="WAL", with_wal=False, name="v1-cold-wal-ro",
            include_completed_round=True,
        )
        before_cw_main = cold_wal.read_bytes()
        cw_wal_path = Path(f"{cold_wal}-wal")
        ro_cw = SqliteResumeStore(
            cold_wal, read_only=True, create_schema=False, journal_mode="DELETE"
        )
        self.assertEqual(len(ro_cw.list_tasks()), 1)
        self.assertEqual(ro_cw.read_formal_result_round(sid).scan_round, 1)
        self.assertTrue(ro_cw.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body)
        ro_cw.verify_integrity()
        self.assertEqual(cold_wal.read_bytes(), before_cw_main)
        if cw_wal_path.exists():
            self.assertEqual(cw_wal_path.stat().st_size, 0)
        with self._ro_uri_conn(cold_wal) as raw:
            self.assertIsNone(
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
                ).fetchone()
            )
            self.assertEqual(
                str(raw.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal"
            )

        # C. 未知 "99" 与非空缺版本键在 DELETE 下只读报错且不补表、不改任何文件字节/目录
        for version_mode, expected_reason in (
            ("v99", "version_unsupported"),
            ("missing_key", "schema_version_missing"),
        ):
            bad_db = self._make_fixture(version_mode, journal_mode="DELETE", name=f"{version_mode}-ro-del")
            before_bad = bad_db.read_bytes()
            before_bad_dir = _directory_snapshot(bad_db.parent)
            ro_bad = SqliteResumeStore(bad_db, read_only=True, create_schema=False)
            for read_call in (
                ro_bad.list_tasks,
                lambda s=sid: ro_bad.read_summary(s),
                lambda s=sid: ro_bad.load_task(s),
                ro_bad.verify_integrity,
            ):
                with self.assertRaises(ResumeStoreError) as caught:
                    read_call()
                self.assertEqual(caught.exception.reason_code, expected_reason)
            self.assertEqual(bad_db.read_bytes(), before_bad)
            self.assertEqual(_directory_snapshot(bad_db.parent), before_bad_dir)

    def test_hot_wal_no_keeper_read_only_matrix_and_uri_proof(self):
        """无 keeper 热 WAL（子进程崩溃遗留已提交未 checkpoint 帧）只读保护与版本拒绝。"""
        sid = f"{RUN_ID}:cable_loss"

        # 1) v1 热 WAL：轮次 7 与 display_name 仅提交在 WAL 内，主库文件中尚无这些事实
        db = self._make_fixture(
            "v1", journal_mode="WAL", with_wal=False, name="v1-hot-wal-no-keeper"
        )
        wal_path = self._crash_wal_commits(db, [
            (
                "INSERT INTO scan_rounds (stage_task_id, scan_round, status, started_at, ended_at, protection_triggered) "
                "VALUES (?, 7, 'completed', ?, ?, 0)",
                (sid, "2026-12-23T01:06:00Z", "2026-12-23T01:07:00Z"),
            ),
            (
                "UPDATE stage_tasks SET display_name = ? WHERE stage_task_id = ?",
                ("WAL_COMMITTED_ONLY_DISPLAY", sid),
            ),
        ])
        before_main = db.read_bytes()
        before_main_sha = hashlib.sha256(before_main).hexdigest()
        before_wal = wal_path.read_bytes()
        before_wal_sha = hashlib.sha256(before_wal).hexdigest()
        before_wal_size = len(before_wal)
        self.assertIn(b"WAL_COMMITTED_ONLY_DISPLAY", before_wal)
        self.assertNotIn(b"WAL_COMMITTED_ONLY_DISPLAY", before_main, "标记必须只在 WAL 中")
        before_other = {
            p.name: _sha256_file(p)
            for p in db.parent.iterdir()
            if p.name not in (db.name, wal_path.name, f"{db.name}-shm")
        }

        connect_calls: list[tuple[tuple, dict]] = []
        trace_sqls: list[str] = []
        real_connect = sqlite3.connect

        def recording_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(trace_sqls.append)
            return conn

        with patch(
            "infrastructure.persistence.sqlite_resume_store.sqlite3.connect",
            side_effect=recording_connect,
        ), patch(
            "infrastructure.persistence.resume_schema.ensure_resume_schema",
            wraps=resume_schema.ensure_resume_schema,
        ) as strict_gate_spy:
            # 无 keeper、每次全新只读实例读完关闭，重复三次验证关闭也不 checkpoint
            for cycle in range(3):
                ro = SqliteResumeStore(
                    db, read_only=True, create_schema=False,
                    journal_mode="WAL", synchronous="FULL",
                )
                listed = ro.list_tasks()
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0].display_name, "WAL_COMMITTED_ONLY_DISPLAY")
                self.assertEqual(
                    ro.load_task(sid).summary.display_name, "WAL_COMMITTED_ONLY_DISPLAY"
                )
                self.assertEqual(
                    ro.read_summary(sid).display_name, "WAL_COMMITTED_ONLY_DISPLAY"
                )
                self.assertEqual(ro.read_progress(sid).planned_points_total, 4)
                rnd = ro.read_formal_result_round(sid)
                self.assertEqual(rnd.scan_round, 7, "必须读到仅存在于 WAL 的轮次 7")
                self.assertTrue(rnd.is_valid_completed)
                self.assertEqual(
                    ro.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body,
                    b'{"fixture":"frozen-config"}',
                )
                ro.verify_integrity()
                with self.subTest(cycle=cycle):
                    self.assertEqual(db.read_bytes(), before_main)
                    self.assertEqual(wal_path.read_bytes(), before_wal)

            # 热 WAL 上只读写调用抛 ResumeStoreError 且零文件副作用
            calls_before_writes = len(connect_calls)
            for write_call in (
                lambda: ro.retire_unfinished_task(sid),
                lambda: ro.close_stale_active_attempts(RUN_ID),
                lambda: ro.update_display_name(sid, "hot-write-deny"),
                lambda: ro.save_attempt(
                    sid,
                    AttemptRecord(
                        stage_task_id=sid,
                        attempt_id=2,
                        started_at=ROUND_STARTED,
                        ended_at=None,
                        outcome=AttemptOutcome.ACTIVE,
                    ),
                ),
                lambda: _commit(ro, sid, "cable_loss"),
            ):
                with self.assertRaises(ResumeStoreError):
                    write_call()
            self.assertEqual(len(connect_calls), calls_before_writes)

        strict_gate_spy.assert_not_called()
        self.assertTrue(connect_calls)
        for args, kwargs in connect_calls:
            self.assertTrue(kwargs.get("uri"), f"非 URI 只读连接: {args}")
            uri_text = str(args[0])
            self.assertTrue(uri_text.startswith("file:") and "mode=ro" in uri_text, uri_text)
            self.assertNotIn("immutable", uri_text.lower())
            self.assertNotIn("mode=rw", uri_text)
        for sql in trace_sqls:
            up = sql.upper().lstrip()
            self.assertFalse(
                up.startswith((
                    "INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP",
                    "BEGIN IMMEDIATE", "PRAGMA JOURNAL_MODE", "PRAGMA SYNCHRONOUS",
                    "PRAGMA WAL_CHECKPOINT",
                )),
                f"只读事务期间出现非只读 SQL: {sql}",
            )

        # 物理保护：主库与已提交未 checkpoint WAL 字节/SHA-256 完全不变，WAL 未删未截断，无关闭 checkpoint
        self.assertEqual(db.read_bytes(), before_main)
        self.assertEqual(_sha256_file(db), before_main_sha)
        self.assertTrue(wal_path.is_file(), "关闭只读连接后 -wal 被删除")
        self.assertEqual(wal_path.read_bytes(), before_wal)
        self.assertEqual(_sha256_file(wal_path), before_wal_sha)
        self.assertEqual(wal_path.stat().st_size, before_wal_size)
        after_other = {
            p.name: _sha256_file(p)
            for p in db.parent.iterdir()
            if p.name not in (db.name, wal_path.name, f"{db.name}-shm")
        }
        self.assertEqual(after_other, before_other)
        with self._ro_uri_conn(db) as raw:
            self.assertIsNone(
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
                ).fetchone(),
                "v1 热 WAL 只读不得创建墓碑表",
            )
            self.assertEqual(resume_schema.detect_schema_version(raw), "1")

        # 2) 热 WAL 下版本被 WAL 改为 "99" 或 WAL 删除版本键：读取/校验均拒绝且不 checkpoint、不改文件
        hot_cases = (
            (
                "99-in-wal",
                [("UPDATE resume_meta SET value='99' WHERE key='schema_version'", ())],
                "version_unsupported",
                "99",
            ),
            (
                "missing-key-in-wal",
                [("DELETE FROM resume_meta WHERE key='schema_version'", ())],
                "schema_version_missing",
                None,
            ),
            (
                "99-inserted-in-wal-on-missing-main",
                [("INSERT INTO resume_meta (key, value) VALUES ('schema_version', '99')", ())],
                "version_unsupported",
                "99",
            ),
        )
        for idx, (label, statements, expected_reason, expected_in_msg) in enumerate(hot_cases):
            base_mode = "missing_key" if "missing-main" in label else "v1"
            hdb = self._make_fixture(
                base_mode, journal_mode="WAL", with_wal=False, name=f"hot-bad-{idx}-{label}"
            )
            hwal = self._crash_wal_commits(hdb, statements)
            # 再提交一条展示名帧确保 WAL 尾部有业务行写入页（兼测读取 WAL 后的连接关闭行为）
            self._crash_wal_commits(hdb, [
                ("UPDATE stage_tasks SET display_name = ? WHERE stage_task_id = ?", (f"HOT_{idx}_NAME", sid)),
            ])
            self.assertTrue(hwal.is_file() and hwal.stat().st_size > 0)
            before_hm = hdb.read_bytes()
            before_hw = hwal.read_bytes()
            before_h_other = {
                p.name: _sha256_file(p)
                for p in hdb.parent.iterdir()
                if p.name not in (hdb.name, hwal.name, f"{hdb.name}-shm")
            }
            ro_bad = SqliteResumeStore(
                hdb, read_only=True, create_schema=False, journal_mode="WAL"
            )
            for name, read_call in (
                ("list_tasks", ro_bad.list_tasks),
                ("read_summary", lambda: ro_bad.read_summary(sid)),
                ("load_task", lambda: ro_bad.load_task(sid)),
                ("read_progress", lambda: ro_bad.read_progress(sid)),
                ("verify_integrity", ro_bad.verify_integrity),
            ):
                with self.subTest(hot_case=label, entry=name):
                    with self.assertRaises(ResumeStoreError) as caught:
                        read_call()
                    self.assertEqual(caught.exception.reason_code, expected_reason)
                    if expected_in_msg is not None:
                        self.assertIn(expected_in_msg, str(caught.exception))

            self.assertEqual(hdb.read_bytes(), before_hm, f"{label}: 主库字节被改变/checkpoint")
            self.assertTrue(hwal.is_file(), f"{label}: -wal 被删除")
            self.assertEqual(hwal.read_bytes(), before_hw, f"{label}: -wal 字节被改写/截断")
            after_h_other = {
                p.name: _sha256_file(p)
                for p in hdb.parent.iterdir()
                if p.name not in (hdb.name, hwal.name, f"{hdb.name}-shm")
            }
            self.assertEqual(after_h_other, before_h_other)
            with self._ro_uri_conn(hdb) as raw:
                self.assertIsNone(
                    raw.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
                    ).fetchone(),
                    f"{label}: 拒绝后不得自动补建墓碑表",
                )
            self.assertEqual(hdb.read_bytes(), before_hm)
            self.assertEqual(hwal.read_bytes(), before_hw)


class ResumeReadOnlyAndRenameS14cTests(unittest.TestCase):
    """S1.4c ①③④：真 ``mode=ro`` 未 checkpoint WAL 保护、只读版本/零写与命名守卫。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def _production_crash_fixture(self, subdir_name="crash-wal"):
        """子进程以生产 ``WAL``+``FULL`` 建库写 2 个有效点与 1 条 ACTIVE 后 ``os._exit(17)``。"""
        import subprocess
        import sys

        run_id = RUN_ID
        sub = self.root / subdir_name
        sub.mkdir(parents=True, exist_ok=True)
        db = sub / "resume.sqlite3"
        report_path = self.root / f"{subdir_name}-writer-report.json"
        marker = f"UNCHECKPOINTED_WAL_ONLY_{subdir_name}"

        code = r"""
import json, os, sqlite3, sys
from pathlib import Path

db_path = sys.argv[1]
report_path = sys.argv[2]
marker = sys.argv[3]
run_id = sys.argv[4]
sys.path.insert(0, sys.argv[5])

from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
from domain.resume.models import (
    AttemptOutcome, AttemptRecord, CommittedPoint, CompletionMarkers,
    LogicalPointIdentity, PlannedMeasurementGrid, ScanRound, ScanRoundStatus,
    StageTaskIdentity,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

store = SqliteResumeStore.for_production(db_path, create_schema=True)

# 写者自身会话持有的打开连接：崩溃前不关闭，确保已提交帧留在 -wal 不被最后连接折叠；
# os._exit(17) 后 OS 回收全部句柄，父进程侧没有任何 keeper 连接。
writer_holder = sqlite3.connect(db_path, isolation_level=None)
assert writer_holder.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
writer_holder.execute("PRAGMA synchronous=FULL")
writer_holder.execute("PRAGMA wal_autocheckpoint=0")

sid = f"{run_id}:cable_loss"
store.create_task(CreateResumeTaskRequest(
    identity=StageTaskIdentity.create(run_id, "cable_loss"),
    grid=PlannedMeasurementGrid(
        stage_task_id=sid, stage="cable_loss",
        frequencies=(1.0, 2.0, 3.0), paths=("path1",),
    ),
    created_at="2026-12-23T01:02:03Z",
    frozen_documents=(
        FrozenDocument(
            stage_task_id=sid, kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=b'{"schema_version":"1.0","frozen":true}',
        ),
        FrozenDocument(
            stage_task_id=sid, kind=FrozenDocumentKind.CALIBRATION,
            schema_version="1.0", body=b'{"path1": 0.25}',
        ),
    ),
))
store.save_attempt(sid, AttemptRecord(
    stage_task_id=sid, attempt_id=1,
    started_at="2026-12-23T01:02:04Z", ended_at=None,
    outcome=AttemptOutcome.ACTIVE,
))
for freq, done in ((1.0, "2026-12-23T01:03:00Z"), (2.0, "2026-12-23T01:04:00Z")):
    store.commit_point(
        sid,
        CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid, measurement_type="cable_loss",
                scan_round=1, frequency_ghz=freq, path="path1",
            ),
            values={"loss_db": -1.25}, valid=True, complete=True,
        ),
        markers=CompletionMarkers(
            stage_task_id=sid, scan_round=1,
            completed_paths=("path1",),
            completed_path_frequencies=tuple(
                ("path1", f) for f in (1.0, 2.0) if f <= freq
            ),
        ),
        scan_round=ScanRound(
            stage_task_id=sid, scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS, started_at="2026-12-23T01:02:03Z",
        ),
    )
store.update_display_name(sid, marker)

# 写者未关闭前用只读查询核实已提交事实可读。
ro_check = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
point_count = ro_check.execute(
    "SELECT COUNT(*) FROM points WHERE stage_task_id = ?", (sid,)
).fetchone()[0]
active_count = ro_check.execute(
    "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ? AND outcome = 'active'", (sid,)
).fetchone()[0]
ro_check.close()
assert point_count == 2 and active_count == 1, (point_count, active_count)

wal_path = Path(f"{db_path}-wal")
main_bytes = Path(db_path).read_bytes()
wal_bytes = wal_path.read_bytes()
report = {
    "point_count": int(point_count),
    "active_count": int(active_count),
    "wal_exists": wal_path.is_file(),
    "wal_size": len(wal_bytes),
    "main_has_marker": marker.encode("utf-8") in main_bytes,
    "wal_has_marker": marker.encode("utf-8") in wal_bytes,
}
Path(report_path).write_text(json.dumps(report), encoding="utf-8")
os._exit(17)
"""
        repo_root = next(
            p for p in Path(__file__).resolve().parents if (p / "tools").is_dir()
        )
        proc = subprocess.run(
            [
                sys.executable, "-B", "-c", code,
                str(db), str(report_path), marker, run_id, str(repo_root),
            ],
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            17,
            f"子进程未按预期 os._exit(17): {proc.returncode}\n"
            f"{proc.stdout.decode('utf-8', errors='replace')}\n"
            f"{proc.stderr.decode('utf-8', errors='replace')}",
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["point_count"], 2)
        self.assertEqual(report["active_count"], 1)
        self.assertTrue(report["wal_exists"] and report["wal_size"] > 0)
        self.assertFalse(report["main_has_marker"], "标记帧必须尚未 checkpoint 进主库")
        self.assertTrue(report["wal_has_marker"], "已提交标记必须位于未 checkpoint -wal 中")
        wal_path = Path(f"{db}-wal")
        self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0)
        return db, wal_path, marker

    @staticmethod
    def _file_state(path: Path):
        path = Path(path)
        if not path.exists():
            return None
        data = path.read_bytes()
        return (len(data), hashlib.sha256(data).hexdigest(), data)

    def test_no_keeper_uncheckpointed_wal_physical_preservation_and_ast(self):
        import ast

        db, wal_path, marker = self._production_crash_fixture("c-wal")
        shm_path = Path(f"{db}-shm")
        before_main = self._file_state(db)
        before_wal = self._file_state(wal_path)
        shm_log = {
            "before_exists": shm_path.is_file(),
            "before_sha256": (
                hashlib.sha256(shm_path.read_bytes()).hexdigest()
                if shm_path.is_file() else None
            ),
            "samples": [],
        }
        other_before = {
            p.name: self._file_state(p)
            for p in db.parent.iterdir()
            if p not in (db, wal_path, shm_path)
        }
        sid = f"{RUN_ID}:cable_loss"

        real_connect = sqlite3.connect
        connect_calls = []
        trace_sqls = []

        def recording_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(trace_sqls.append)
            return conn

        from application.resume.management_service import ResumeDiscoveryService
        from domain.resume.models import ResumeLifecycleState

        with patch(
            "infrastructure.persistence.sqlite_resume_store.sqlite3.connect",
            side_effect=recording_connect,
        ):
            for cycle in range(3):
                with self.subTest(cycle=cycle):
                    ro = SqliteResumeStore(
                        db, read_only=True, create_schema=False, journal_mode="WAL"
                    )
                    discovery = ResumeDiscoveryService(ro)
                    listed = discovery.list_incomplete_tasks()
                    self.assertEqual(len(listed), 1)
                    self.assertEqual(listed[0].stage_task_id, sid)
                    self.assertEqual(listed[0].display_name, marker)
                    self.assertEqual(listed[0].progress.committed_valid_points, 2)
                    self.assertIs(
                        listed[0].resume_state, ResumeLifecycleState.MEASURING
                    )
                    detail = discovery.load_task(sid)
                    self.assertEqual(len(detail.points), 2)
                    self.assertEqual(len(detail.attempts), 1)
                    self.assertIs(detail.attempts[0].outcome, AttemptOutcome.ACTIVE)
                    summary = ro.read_summary(sid)
                    self.assertIs(summary.resume_state, ResumeLifecycleState.MEASURING)
                    self.assertEqual(discovery.read_summary(sid), summary)
                    progress = ro.read_progress(sid)
                    self.assertEqual(discovery.read_progress(sid), progress)
                    self.assertEqual(progress.committed_valid_points, 2)
                    self.assertIsNotNone(progress.last_committed)
                    self.assertEqual(progress.last_committed.point.frequency_ghz, 2.0)
                    frozen = discovery.read_frozen_document(
                        sid, FrozenDocumentKind.CONFIG
                    )
                    self.assertTrue(frozen.body)
                    ro.verify_integrity()

                    # 每次关闭后物理字节核对。
                    self.assertEqual(self._file_state(db), before_main)
                    self.assertEqual(self._file_state(wal_path), before_wal)
                    shm_log["samples"].append(
                        {
                            "cycle": cycle,
                            "exists": shm_path.is_file(),
                            "sha256": (
                                hashlib.sha256(shm_path.read_bytes()).hexdigest()
                                if shm_path.is_file() else None
                            ),
                        }
                    )

        self.assertTrue(connect_calls)
        for args, kwargs in connect_calls:
            self.assertEqual(kwargs.get("uri"), True)
            uri = str(args[0])
            self.assertTrue(uri.startswith("file:") and "mode=ro" in uri, uri)
            self.assertNotIn("immutable", uri.lower())
        for sql in trace_sqls:
            normalized = " ".join(sql.upper().split())
            self.assertFalse(
                normalized.startswith(
                    (
                        "CREATE", "INSERT", "UPDATE", "DELETE", "ALTER", "DROP",
                        "REPLACE", "BEGIN IMMEDIATE", "VACUUM", "REINDEX",
                        "PRAGMA JOURNAL_MODE", "PRAGMA SYNCHRONOUS",
                        "PRAGMA WAL_CHECKPOINT",
                    )
                ),
                f"只读链路执行了非只读 SQL: {sql}",
            )
        # 同时核对 PRAGMA query_only/foreign_keys/busy_timeout 已执行。
        pragma_set = {" ".join(s.upper().split()) for s in trace_sqls}
        self.assertTrue(any(s.startswith("PRAGMA QUERY_ONLY") for s in pragma_set))

        # AST / 源码断言：无 immutable=1，只读分支无 journal_mode / synchronous 执行。
        source_path = (
            Path.cwd() / "infrastructure" / "persistence" / "sqlite_resume_store.py"
        )
        source_text = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source_text)
        # 所有 sqlite3.connect 调用的 AST 参数均不含 immutable URI 参数/关键字。
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
            func_src = ast.get_source_segment(source_text, call.func) or ""
            if func_src.endswith("connect") and (
                isinstance(call.func, ast.Attribute) and call.func.attr == "connect"
            ):
                for kw in call.keywords:
                    self.assertNotEqual(kw.arg, "immutable")
        store_cls = next(
            node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "SqliteResumeStore"
        )
        connect_fn = next(
            node for node in store_cls.body
            if isinstance(node, ast.FunctionDef) and node.name == "_connect"
        )
        # ast.unparse 去除注释，仅对可执行代码与字符串常量断言。
        connect_code = ast.unparse(connect_fn)
        self.assertIn("mode=ro", connect_code)
        self.assertIn("uri=True", connect_code)
        self.assertIn("PRAGMA query_only = ON", connect_code)
        self.assertIn("PRAGMA foreign_keys = ON", connect_code)
        self.assertIn("PRAGMA busy_timeout", connect_code)
        ro_branch = connect_code.split("if write:", 1)[1]
        self.assertNotIn("immutable", ro_branch.lower())
        self.assertNotIn("synchronous", ro_branch.lower())
        self.assertNotIn("journal_mode", ro_branch.lower())
        self.assertNotIn("_apply_journal_mode", ro_branch)
        self.assertNotIn("create_resume_schema", ro_branch)
        self.assertNotIn("ensure_resume_schema", ro_branch)
        self.assertNotIn("mode=rw", ro_branch)
        self.assertNotIn("mode=rwc", ro_branch)
        self.assertNotIn("immutable=1", source_text)
        self.assertNotIn("immutable", connect_code.lower())
        self.assertNotIn("synchronous", connect_code.lower())
        self.assertNotIn("journal_mode", connect_code.lower())

        self.assertTrue(db.is_file())
        self.assertTrue(wal_path.is_file())
        self.assertEqual(self._file_state(db), before_main)
        self.assertEqual(self._file_state(wal_path), before_wal)
        other_after = {
            p.name: self._file_state(p)
            for p in db.parent.iterdir()
            if p not in (db, wal_path, shm_path)
        }
        self.assertEqual(other_after, other_before)
        # 记录 -shm 观察结果供证据留存（不断言字节恒等，仅要求主库/WAL 恒等且未丢 -shm）。
        shm_json = json.dumps(shm_log, indent=2)
        (self.root / "shm-observation-log.json").write_text(
            shm_json, encoding="utf-8"
        )
        import sys as _sys

        _sys.stderr.write("S14C_SHM_OBSERVATION_LOG=" + shm_json.replace("\n", " ") + "\n")

    def test_read_only_write_methods_rejected_before_any_connection_or_io(self):
        db, wal_path, _marker = self._production_crash_fixture("c-wal-zero-write")
        sid = f"{RUN_ID}:cable_loss"
        ro = SqliteResumeStore(
            db, read_only=True, create_schema=False, journal_mode="WAL"
        )
        before_main = self._file_state(db)
        before_wal = self._file_state(wal_path)
        before_dir = _directory_snapshot(db.parent)

        real_connect = sqlite3.connect
        opened = []

        def spy_connect(*args, **kwargs):
            opened.append((args, kwargs))
            return real_connect(*args, **kwargs)

        create_req = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create("20261223T010299Z_newsid", "cable_loss"),
            grid=_grid("20261223T010299Z_newsid:cable_loss", "cable_loss"),
            created_at=CREATED_AT,
            frozen_documents=(
                _config_document("20261223T010299Z_newsid:cable_loss"),
            ),
        )
        active_attempt = AttemptRecord(
            stage_task_id=sid,
            attempt_id=9,
            started_at=ROUND_STARTED,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )
        from domain.resume.models import RecoveryPosition

        position = RecoveryPosition(
            stage_task_id=sid, scan_round=1, point=None, valid_points=2
        )
        from application.dto.resume import DeliveryTransitionRequest

        write_calls = (
            lambda: ro.create_task(create_req),
            lambda: _commit(ro, sid, "cable_loss"),
            lambda: ro.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            ),
            lambda: ro.save_scan_round(sid, _round(sid)),
            lambda: ro.save_attempt(sid, active_attempt),
            lambda: ro.save_interruption(
                sid,
                InterruptionRecord(
                    stage_task_id=sid,
                    attempt_id=1,
                    started_at=ROUND_STARTED,
                    interrupted_at=ROUND_ENDED,
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.MANUAL_STOP,
                    abnormal=False,
                ),
            ),
            lambda: ro.save_recovery(
                sid,
                RecoveryRecord(
                    stage_task_id=sid,
                    attempt_id=1,
                    resumed_at=ROUND_ENDED,
                    start_position=ResumeStartPosition(
                        stage_task_id=sid,
                        stage="cable_loss",
                        scan_round=1,
                        path="path1",
                        frequency_ghz=3.0,
                        power_dbm=None,
                        target_input_dbm=None,
                        reason="next_incomplete",
                    ),
                    explicit_continue=True,
                    safety_check_id="chk-1",
                    protection_rescan=False,
                ),
            ),
            lambda: ro.save_protection(
                sid,
                ProtectionRecord(
                    stage_task_id=sid,
                    triggered=True,
                    active=True,
                    operator_cleared=False,
                    trigger_reason="保护",
                    triggered_round=1,
                    triggered_point=_point(sid, "cable_loss").point,
                ),
            ),
            lambda: ro.update_display_name(sid, "只读命名拒绝"),
            lambda: ro.retire_unfinished_task(sid),
            lambda: ro.close_stale_active_attempts(RUN_ID),
            # 即便参数本身非法，read_only 也必须在参数校验/开写连接前抛 ResumeStoreError。
            lambda: ro.update_display_name("bad-id", ""),
            lambda: ro.retire_unfinished_task("bad-id"),
            lambda: ro.save_attempt("bad-id", None),
            lambda: ro.commit_point("bad-id", None, markers=None, scan_round=None),
            lambda: ro.transition_delivery_status(None),
        )
        with patch(
            "infrastructure.persistence.sqlite_resume_store.sqlite3.connect",
            side_effect=spy_connect,
        ), patch.object(
            SqliteResumeStore, "_open_rw_connection", wraps=SqliteResumeStore._open_rw_connection
        ) as rw_spy:
            for index, call in enumerate(write_calls):
                with self.subTest(index=index):
                    with self.assertRaises(ResumeStoreError) as caught:
                        call()
                    self.assertEqual(caught.exception.reason_code, "read_only_store")
            rw_spy.assert_not_called()
        self.assertEqual(opened, [], "只读写拒绝前不得打开任何新 SQLite 连接")
        self.assertEqual(self._file_state(db), before_main)
        self.assertEqual(self._file_state(wal_path), before_wal)
        self.assertEqual(_directory_snapshot(db.parent), before_dir)

    def test_read_only_version_matrix_v1_v2_unknown_missing_blank_corrupt(self):
        version_cases = (
            ("v1", None, True),
            ("v2", None, True),
            ("v99", "version_unsupported", False),
            ("missing_key", "schema_version_missing", False),
            ("blank", "schema_version_missing", False),
        )
        from domain.resume.models import ResumeLifecycleState

        for version_mode, expected_reason, should_read in version_cases:
            for journal_mode in ("DELETE", "WAL"):
                with self.subTest(version=version_mode, journal=journal_mode):
                    sub = self.root / f"ver-{version_mode}-{journal_mode}"
                    sub.mkdir()
                    db = sub / "resume.sqlite3"
                    with _raw_conn(db, isolation_level=None) as conn:
                        conn.execute(f"PRAGMA journal_mode={journal_mode}")
                        for stmt in resume_schema.SCHEMA_STATEMENTS:
                            if (
                                resume_schema.RETIRED_STAGE_TASKS_TABLE in stmt
                                and str(stmt).lstrip().upper().startswith("CREATE TABLE")
                            ):
                                continue
                            conn.execute(stmt)
                        if version_mode != "missing_key":
                            value = {
                                "v1": "1", "v2": "2", "v99": "99", "blank": "   "
                            }[version_mode]
                            conn.execute(
                                "INSERT INTO resume_meta (key, value) VALUES ('schema_version', ?)",
                                (value,),
                            )
                        sid = f"{RUN_ID}:cable_loss"
                        conn.execute(
                            "INSERT INTO stage_tasks (stage_task_id, run_id, stage, created_at, measurement_type, "
                            "formal_result_schema_version, formal_result_status, delivery_status, "
                            "planned_frequencies_json, planned_paths_json, planned_target_inputs_json, "
                            "planned_power_points_json, planned_points_total) "
                            "VALUES (?, ?, 'cable_loss', ?, 'cable_loss', '1.0', 'completed', 'MEASURING', "
                            "'[1.0,2.0]', '[\"path1\",\"path2\"]', '[]', '[]', 4)",
                            (sid, RUN_ID, CREATED_AT),
                        )
                        body = b'{"v":1}'
                        conn.execute(
                            "INSERT INTO frozen_documents (stage_task_id, kind, schema_version, sha256, byte_size, body, created_at) "
                            "VALUES (?, 'config', '1.0', ?, ?, ?, ?)",
                            (sid, hashlib.sha256(body).hexdigest(), len(body), body, CREATED_AT),
                        )
                        conn.execute(
                            "INSERT INTO progress_snapshots (stage_task_id, scan_round, planned_points_total, committed_valid_points, updated_at) "
                            "VALUES (?, 1, 4, 0, ?)",
                            (sid, CREATED_AT),
                        )
                        conn.execute(
                            "INSERT INTO completion_markers (stage_task_id, scan_round, completed_paths_json, completed_path_frequencies_json, "
                            "completed_frequencies_json, completed_target_points_json, updated_at) "
                            "VALUES (?, 1, '[]', '[]', '[]', '[]', ?)",
                            (sid, CREATED_AT),
                        )
                        conn.execute(
                            "INSERT INTO attempts (stage_task_id, attempt_id, started_at, ended_at, outcome) "
                            "VALUES (?, 1, ?, NULL, 'active')",
                            (sid, ROUND_STARTED),
                        )
                    # 确保 WAL 模式库已关闭初始连接（若有 -wal 已折叠则保持冷状态），记录字节快照。
                    before_main = self._file_state(db)
                    before_dir = _directory_snapshot(sub)
                    ro = SqliteResumeStore(
                        db, read_only=True, create_schema=False, journal_mode="DELETE"
                    )
                    self.assertFalse(hasattr(ro, "immutable"))
                    if should_read:
                        self.assertEqual(len(ro.list_tasks()), 1)
                        self.assertEqual(ro.load_task(sid).attempts[0].outcome, AttemptOutcome.ACTIVE)
                        summary = ro.read_summary(sid)
                        self.assertIs(summary.resume_state, ResumeLifecycleState.MEASURING)
                        self.assertEqual(ro.read_progress(sid).committed_valid_points, 0)
                        self.assertEqual(
                            ro.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body,
                            body,
                        )
                        ro.verify_integrity()
                        with self.assertRaises(ResumeStoreError):
                            ro.read_formal_result_round(sid)
                        # v1 可读且不得创建墓碑表
                        with self._ro_query(db) as raw:
                            tables = {
                                row[0] for row in raw.execute(
                                    "SELECT name FROM sqlite_master WHERE type='table'"
                                ).fetchall()
                            }
                        if version_mode == "v1":
                            self.assertNotIn("retired_stage_task_ids", tables)
                    else:
                        for read_call in (
                            ro.list_tasks,
                            lambda: ro.read_summary(sid),
                            lambda: ro.load_task(sid),
                            lambda: ro.read_progress(sid),
                            ro.verify_integrity,
                        ):
                            with self.assertRaises(ResumeStoreError) as caught:
                                read_call()
                            self.assertEqual(
                                caught.exception.reason_code, expected_reason
                            )
                    self.assertEqual(self._file_state(db), before_main)
                    # 辅助文件按 S1.4a ③：主库字节不变，冷 WAL 只允许 0 字节 -wal 与 -shm，
                    # 既有 -wal 不被改写/截断，绝不新增其它业务表文件。
                    after_names = {p.name for p in sub.iterdir()}
                    self.assertTrue(
                        after_names <= {"resume.sqlite3", "resume.sqlite3-wal", "resume.sqlite3-shm"},
                        f"只读产生意外文件: {after_names - before_dir.keys()}",
                    )
                    wal_file = sub / "resume.sqlite3-wal"
                    if "resume.sqlite3-wal" in before_dir:
                        self.assertEqual(self._file_state(wal_file)[1], before_dir["resume.sqlite3-wal"])
                    elif wal_file.exists():
                        self.assertEqual(wal_file.stat().st_size, 0)
                    if version_mode == "v1":
                        with self._ro_query(db) as raw:
                            has_tomb = raw.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                (resume_schema.RETIRED_STAGE_TASKS_TABLE,),
                            ).fetchone()
                        self.assertIsNone(has_tomb, "v1 只读绝不自动补建墓碑表")

        # 非 SQLite 垃圾文件：只读报 ResumeStoreError/ResumeStoreCorruptionError 且字节不变。
        corrupt_dir = self.root / "corrupt-ro"
        corrupt_dir.mkdir()
        corrupt_db = corrupt_dir / "resume.sqlite3"
        corrupt_db.write_bytes(b"NOT A SQLITE DATABASE AT ALL" + b"\x00" * 4096)
        corrupt_before = self._file_state(corrupt_db)
        corrupt_dir_before = _directory_snapshot(corrupt_dir)
        ro_corrupt = SqliteResumeStore(
            corrupt_db, read_only=True, create_schema=False
        )
        for call in (ro_corrupt.list_tasks, ro_corrupt.verify_integrity):
            with self.assertRaises(ResumeStoreError) as caught:
                call()
            self.assertIn(
                caught.exception.reason_code,
                ("store_corrupt", "store_read_error", "schema_version_missing"),
            )
        self.assertEqual(self._file_state(corrupt_db), corrupt_before)
        self.assertEqual(_directory_snapshot(corrupt_dir), corrupt_dir_before)

        # 既有缺失文件语义：list_tasks 返回 () 不建文件，按 ID 读取抛 ResumeStoreError。
        missing_dir = self.root / "missing-ro"
        missing_dir.mkdir()
        missing_ro = SqliteResumeStore(
            missing_dir / "resume.sqlite3", read_only=True, create_schema=False
        )
        self.assertEqual(missing_ro.list_tasks(), ())
        with self.assertRaises(ResumeStoreError):
            missing_ro.read_summary(f"{RUN_ID}:cable_loss")
        self.assertEqual(list(missing_dir.iterdir()), [])

    @staticmethod
    @contextmanager
    def _ro_query(db: Path):
        uri = f"{db.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        try:
            yield conn
        finally:
            conn.close()

    def _transition_to_delivery(self, store, sid, target):
        if target is TaskDeliveryStatus.PENDING_PUBLISH:
            _commit_full_grid(store, sid, "cable_loss", _grid(sid, "cable_loss"))
            d = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=target,
                    facts=_full_facts(),
                )
            )
            self.assertTrue(d.allowed, d.reason_code)
            return
        # 其余目标状态均先链式推进到 PENDING_PUBLISH 再到 PENDING_DELIVERY。
        self._transition_to_delivery(store, sid, TaskDeliveryStatus.PENDING_PUBLISH)
        d = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=_full_facts(),
            )
        )
        self.assertTrue(d.allowed, d.reason_code)
        if target is TaskDeliveryStatus.PENDING_DELIVERY:
            return
        if target is TaskDeliveryStatus.DELIVERY_FAILED:
            facts = DeliveryFacts(
                manifest_failed_artifact=True, delivery_failure=True
            )
            reason = "交付失败原因"
        elif target is TaskDeliveryStatus.REPAIRING:
            facts = DeliveryFacts(
                formal_result_registered=True,
                completed_artifact_issue=True,
                explicit_repair=True,
            )
            reason = None
        elif target is TaskDeliveryStatus.DELIVERED:
            facts = _full_facts()
            reason = None
        else:
            raise AssertionError(f"unexpected target {target}")
        d = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                target=target,
                facts=facts,
                delivery_reason=reason,
            )
        )
        self.assertTrue(d.allowed, f"transition to {target} failed: {d.reason_code}")

    def test_rename_delivery_matrix_and_tombstone_guards_in_store(self):
        from domain.resume.models import ResumeLifecycleState

        non_measuring = (
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        )
        # 非 MEASURING 五种交付态逐一拒绝（PENDING_PUBLISH 另含 STOPPED/MEASUREMENT_COMPLETE 组合）。
        cases = []
        for status in non_measuring:
            cases.append((f"state-{status.value}", status, None))
        cases.append(("pp-stopped", TaskDeliveryStatus.PENDING_PUBLISH, AttemptOutcome.STOPPED))
        cases.append(("pp-completed", TaskDeliveryStatus.PENDING_PUBLISH, AttemptOutcome.COMPLETED))

        for label, status, attempt_outcome in cases:
            with self.subTest(case=label):
                sub = self.root / label
                sub.mkdir()
                db = sub / "resume.sqlite3"
                store = SqliteResumeStore(db, journal_mode="DELETE")
                sid = _create(store, "cable_loss")
                self._transition_to_delivery(store, sid, status)
                if attempt_outcome is AttemptOutcome.STOPPED:
                    store.save_attempt(
                        sid,
                        AttemptRecord(
                            stage_task_id=sid,
                            attempt_id=1,
                            started_at=ROUND_STARTED,
                            ended_at=ROUND_ENDED,
                            outcome=AttemptOutcome.STOPPED,
                            interruption=InterruptionRecord(
                                stage_task_id=sid,
                                attempt_id=1,
                                started_at=ROUND_STARTED,
                                interrupted_at=ROUND_ENDED,
                                time_known=True,
                                reason_known=True,
                                kind=InterruptionKind.MANUAL_STOP,
                                abnormal=False,
                            ),
                        ),
                    )
                elif attempt_outcome is AttemptOutcome.COMPLETED:
                    store.save_attempt(
                        sid,
                        AttemptRecord(
                            stage_task_id=sid,
                            attempt_id=1,
                            started_at=ROUND_STARTED,
                            ended_at=ROUND_ENDED,
                            outcome=AttemptOutcome.COMPLETED,
                        ),
                    )
                if attempt_outcome is AttemptOutcome.STOPPED:
                    self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.STOPPED)
                elif attempt_outcome is AttemptOutcome.COMPLETED:
                    self.assertIs(
                        store.read_summary(sid).resume_state,
                        ResumeLifecycleState.MEASUREMENT_COMPLETE,
                    )
                before_stage = _stage_snapshot(db, sid)
                before_main = self._file_state(db)
                with self.assertRaises(ResumeStoreError) as caught:
                    store.update_display_name(sid, "不可改名")
                self.assertEqual(caught.exception.reason_code, "delivery_state_not_measuring")
                self.assertEqual(_stage_snapshot(db, sid), before_stage)
                self.assertEqual(self._file_state(db), before_main)
                self.assertIsNone(store.read_summary(sid).display_name)

        # 墓碑化身份拒绝改名（即便存在活动行与墓碑并存冲突，也先按墓碑拒绝）。
        tomb_dir = self.root / "tombstoned"
        tomb_dir.mkdir()
        tdb = tomb_dir / "resume.sqlite3"
        tstore = SqliteResumeStore(tdb, journal_mode="DELETE")
        tsid = _create(tstore, "cable_loss")
        tstore.retire_unfinished_task(tsid)
        # 绕过 create_task 的防复用直接伪造活动行，验证墓碑守卫仍独立拒绝改名。
        with _raw_conn(tdb, isolation_level=None) as raw:
            raw.execute(
                "INSERT INTO stage_tasks (stage_task_id, run_id, stage, created_at, measurement_type, "
                "formal_result_schema_version, formal_result_status, delivery_status, "
                "planned_frequencies_json, planned_paths_json, planned_target_inputs_json, "
                "planned_power_points_json, planned_points_total) "
                "VALUES (?, ?, 'cable_loss', ?, 'cable_loss', '1.0', 'completed', 'MEASURING', "
                "'[1.0,2.0]', '[\"path1\",\"path2\"]', '[]', '[]', 4)",
                (tsid, RUN_ID, "2026-12-24T00:00:00Z"),
            )
            raw.execute(
                "INSERT INTO frozen_documents (stage_task_id, kind, schema_version, sha256, byte_size, body, created_at) "
                "SELECT ?, kind, schema_version, sha256, byte_size, body, created_at "
                "FROM frozen_documents WHERE stage_task_id LIKE '%:amplifier' LIMIT 1",
                (tsid,),
            )
        # 上面库内没有 amplifier 冻结行，补一条合法冻结正文（sha256 与 body 一致）。
        body = b'{"tomb":true}'
        with _raw_conn(tdb, isolation_level=None) as raw:
            raw.execute("DELETE FROM frozen_documents WHERE stage_task_id = ?", (tsid,))
            raw.execute(
                "INSERT INTO frozen_documents (stage_task_id, kind, schema_version, sha256, byte_size, body, created_at) "
                "VALUES (?, 'config', '1.0', ?, ?, ?, ?)",
                (tsid, hashlib.sha256(body).hexdigest(), len(body), body, CREATED_AT),
            )
            raw.execute(
                "INSERT INTO progress_snapshots (stage_task_id, scan_round, planned_points_total, committed_valid_points, updated_at) "
                "VALUES (?, 1, 4, 0, ?)",
                (tsid, CREATED_AT),
            )
            raw.execute(
                "INSERT INTO completion_markers (stage_task_id, scan_round, completed_paths_json, completed_path_frequencies_json, "
                "completed_frequencies_json, completed_target_points_json, updated_at) "
                "VALUES (?, 1, '[]', '[]', '[]', '[]', ?)",
                (tsid, CREATED_AT),
            )
        before_tomb_name = tstore.read_summary(tsid).display_name
        with self.assertRaises(ResumeStoreError) as tomb_err:
            tstore.update_display_name(tsid, "墓碑改名")
        self.assertEqual(tomb_err.exception.reason_code, "stage_task_id_retired")
        self.assertEqual(tstore.read_summary(tsid).display_name, before_tomb_name)
        # 已删除且无活动行的墓碑身份同样拒绝
        with _raw_conn(tdb, isolation_level=None) as raw:
            raw.execute("DELETE FROM stage_tasks WHERE stage_task_id = ?", (tsid,))
        with self.assertRaises(ResumeStoreError) as tomb_err2:
            tstore.update_display_name(tsid, "墓碑改名2")
        self.assertEqual(tomb_err2.exception.reason_code, "stage_task_id_retired")

        # 不存在行拒绝且 reason_code 明确；空白/首尾空白/非 str 名称拒绝。
        with self.assertRaises(ResumeStoreError) as nf_err:
            tstore.update_display_name(f"{RUN_ID}:amplifier", "合法名")
        self.assertEqual(nf_err.exception.reason_code, "stage_task_not_found")
        live = _create(tstore, "amplifier")
        for bad_name in ("", "   ", " 首尾空格 ", None, 123):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ResumeStoreError) as name_err:
                    tstore.update_display_name(live, bad_name)
                self.assertEqual(name_err.exception.reason_code, "invalid_display_name")
        self.assertIsNone(tstore.read_summary(live).display_name)

        # 构造后版本漂移在 update_display_name 写事务内拒绝且不抛未转换 ResumeSchemaError。
        drift_dir = self.root / "rename-drift"
        drift_dir.mkdir()
        ddb = drift_dir / "resume.sqlite3"
        dstore = SqliteResumeStore(ddb, journal_mode="DELETE")
        dsid = _create(dstore, "cable_loss")
        with _raw_conn(ddb, isolation_level=None) as raw:
            raw.execute("UPDATE resume_meta SET value = '99' WHERE key = 'schema_version'")
        with self.assertRaises(ResumeStoreError) as drift_err:
            dstore.update_display_name(dsid, "漂移改名")
        self.assertEqual(drift_err.exception.reason_code, "version_unsupported")

        # 镜像不一致（delivery_states 与 stage_tasks 不一致）也拒绝改名。
        mirror_dir = self.root / "mirror-mismatch"
        mirror_dir.mkdir()
        mdb = mirror_dir / "resume.sqlite3"
        mstore = SqliteResumeStore(mdb, journal_mode="DELETE")
        msid = _create(mstore, "cable_loss")
        with _raw_conn(mdb, isolation_level=None) as raw:
            raw.execute("DROP TRIGGER stage_tasks_delivery_update")
            raw.execute(
                "UPDATE delivery_states SET delivery_status = 'PENDING_PUBLISH' WHERE stage_task_id = ?",
                (msid,),
            )
        with self.assertRaises(ResumeStoreError) as mirror_err:
            mstore.update_display_name(msid, "镜像不一致")
        self.assertEqual(mirror_err.exception.reason_code, "delivery_state_not_measuring")

    def test_rename_success_updates_only_target_display_name_and_keeps_facts(self):
        from domain.resume.models import ResumeLifecycleState

        pos_dir = self.root / "pos"
        pos_dir.mkdir()
        store = SqliteResumeStore(pos_dir / "resume.sqlite3", journal_mode="DELETE")
        cable = _create(store, "cable_loss")
        amp = _create(store, "amplifier")
        _commit(store, cable, "cable_loss", frequency=1.0)
        cable_before = _stage_snapshot(store.database_path, cable)
        amp_before = _stage_snapshot(store.database_path, amp)
        summary_before = store.read_summary(cable)

        updated = store.update_display_name(cable, "线损-命名甲")
        self.assertEqual(updated.display_name, "线损-命名甲")
        self.assertIsNone(store.read_summary(amp).display_name)

        after_cable = _stage_snapshot(store.database_path, cable)
        # 仅 stage_tasks.display_name 变化，其余任务级表逐行相等。
        for table in cable_before:
            if table == "stage_tasks":
                continue
            self.assertEqual(after_cable[table], cable_before[table], table)
        self.assertEqual(len(after_cable["stage_tasks"]), 1)
        row_before = cable_before["stage_tasks"][0]
        row_after = after_cable["stage_tasks"][0]
        self.assertEqual(
            {k: v for k, v in row_after.items() if k != "display_name"},
            {k: v for k, v in row_before.items() if k != "display_name"},
        )
        self.assertEqual(_stage_snapshot(store.database_path, amp), amp_before)
        self.assertIs(updated.resume_state, summary_before.resume_state)
        self.assertEqual(updated.progress.committed_valid_points, 1)
        self.assertIsNot(updated.resume_state, ResumeLifecycleState.DELETED)


def resume_storage_policy_journal_mode(db_path):
    with _raw_conn(db_path) as c:
        return str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower()


def resume_storage_policy_sync_mode(db_path, store):
    # 在 store 写事务内实测 synchronous（FULL=2），与真实 WAL 连接语义一致。
    with store._transaction() as conn:
        return int(conn.execute("PRAGMA synchronous").fetchone()[0])


def _all_task_and_tombstone_rows(db_path):
    with _connect(db_path) as connection:
        tables = (*TASK_SCOPED_TABLES, "retired_stage_task_ids")
        existing = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        snapshot = {}
        for table in tables:
            if table not in existing:
                continue
            rows = [
                dict(row)
                for row in connection.execute(f"SELECT * FROM {table}").fetchall()
            ]
            snapshot[table] = tuple(
                tuple(sorted(row.items())) for row in sorted(rows, key=repr)
            )
        return snapshot


def _seed_attempt_with_interruption(store, stage_task_id, attempt_id, outcome, *, minute):
    started = f"2026-12-23T02:{minute:02d}:00Z"
    ended = f"2026-12-23T02:{minute:02d}:30Z"
    interruption = None
    if outcome is not AttemptOutcome.COMPLETED:
        interruption = InterruptionRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started,
            interrupted_at=ended,
            time_known=True,
            reason_known=True,
            kind=(
                InterruptionKind.MANUAL_STOP
                if outcome is AttemptOutcome.STOPPED
                else InterruptionKind.COMMUNICATION_ERROR
            ),
            abnormal=False,
        )
    store.save_attempt(
        stage_task_id,
        AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started,
            ended_at=ended,
            outcome=outcome,
            interruption=interruption,
        ),
    )


def _run_retire_crash_child(db_text: str, stage_task_id: str, crash_after_sql: str) -> None:
    import os as _os

    store = SqliteResumeStore(
        db_text, journal_mode="WAL", synchronous="FULL", create_schema=False
    )
    real_open = store._open_rw_connection

    class _CrashConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            cursor = self._inner.execute(sql, *args, **kwargs)
            if isinstance(sql, str) and crash_after_sql in sql:
                _os._exit(23)
            return cursor

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    store._open_rw_connection = lambda p: _CrashConn(real_open(p))
    store.retire_unfinished_task(stage_task_id)
    _os._exit(99)


def _commit_cable_coordinate(store, sid, freq, path):
    store.commit_point(
        sid,
        CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="cable_loss",
                scan_round=1,
                frequency_ghz=freq,
                path=path,
            ),
            values={"loss_db": -1.2},
            valid=True,
            complete=True,
        ),
        markers=CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_path_frequencies=((path, freq),),
        ),
        scan_round=_round(sid, scan_round=1, ended=False),
    )


class ResumeRetireUnfinishedTaskS14dTests(unittest.TestCase):
    """S1.4d `retire_unfinished_task` 完整守卫矩阵、先墓碑幂等、回滚与崩溃恢复。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def _new_store(self, label):
        db = self.root / label / "resume.sqlite3"
        db.parent.mkdir(parents=True, exist_ok=True)
        store = SqliteResumeStore(
            db,
            journal_mode="WAL",
            synchronous="FULL",
            clock=lambda: "2026-12-24T12:30:00Z",
        )
        return store, db

    def _seed_lifecycle(self, store, stage, lifecycle_name):
        from domain.resume.models import ResumeLifecycleState

        sid = _create(store, stage)
        grid = _grid(sid, stage)
        if lifecycle_name == "MEASURING":
            pass
        elif lifecycle_name == "STOPPED":
            _commit(store, sid, stage)
            _seed_attempt_with_interruption(
                store, sid, 1, AttemptOutcome.STOPPED, minute=10
            )
        elif lifecycle_name == "INTERRUPTED":
            _commit(store, sid, stage)
            _seed_attempt_with_interruption(
                store, sid, 1, AttemptOutcome.INTERRUPTED, minute=11
            )
        elif lifecycle_name == "PROTECTION_BLOCKED":
            _commit(store, sid, stage)
            store.save_protection(
                sid,
                ProtectionRecord(
                    stage_task_id=sid,
                    triggered=True,
                    active=True,
                    operator_cleared=False,
                    trigger_reason="输入功率保护触发",
                    triggered_round=1,
                    triggered_point=_point(sid, stage).point,
                ),
            )
        elif lifecycle_name == "MEASUREMENT_COMPLETE":
            _commit_full_grid(store, sid, stage, grid)
            store.save_attempt(
                sid,
                AttemptRecord(
                    stage_task_id=sid,
                    attempt_id=1,
                    started_at=ROUND_STARTED,
                    ended_at=ROUND_ENDED,
                    outcome=AttemptOutcome.COMPLETED,
                ),
            )
        else:
            raise AssertionError(f"未知生命周期夹具: {lifecycle_name}")
        self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState[lifecycle_name])
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )
        return sid

    def test_complete_delivery_x_lifecycle_matrix_rejected_at_store_level(self):
        from domain.resume.models import ResumeLifecycleState

        statuses = [
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        ]
        lifecycles = (
            "MEASURING",
            "STOPPED",
            "INTERRUPTED",
            "PROTECTION_BLOCKED",
            "MEASUREMENT_COMPLETE",
        )
        case_index = 0
        for status in statuses:
            for lifecycle_name in lifecycles:
                case_index += 1
                with self.subTest(status=status.value, lifecycle=lifecycle_name):
                    store, db = self._new_store(f"matrix-{case_index}")
                    sibling = _create(store, "driver_mapping")
                    sid = self._seed_lifecycle(store, "cable_loss", lifecycle_name)
                    reason_field = (
                        "交付异常原因"
                        if status
                        in (
                            TaskDeliveryStatus.DELIVERY_FAILED,
                            TaskDeliveryStatus.REPAIRING,
                        )
                        else None
                    )
                    with _raw_conn(db, isolation_level=None) as raw:
                        raw.execute(
                            "UPDATE stage_tasks SET delivery_status = ?, delivery_reason = ? "
                            "WHERE stage_task_id = ?",
                            (status.value, reason_field, sid),
                        )
                    summary = store.read_summary(sid)
                    self.assertIs(summary.delivery_status, status)
                    self.assertIs(
                        summary.resume_state, ResumeLifecycleState[lifecycle_name]
                    )
                    before_all = _all_task_and_tombstone_rows(db)
                    before_target = _stage_snapshot(db, sid)
                    before_sibling = _stage_snapshot(db, sibling)
                    with self.assertRaises(ResumeStoreError) as caught:
                        store.retire_unfinished_task(sid)
                    self.assertEqual(
                        caught.exception.reason_code, "delivery_state_not_measuring"
                    )
                    self.assertTrue(caught.exception.reason_code)
                    self.assertEqual(_all_task_and_tombstone_rows(db), before_all)
                    self.assertEqual(_stage_snapshot(db, sid), before_target)
                    self.assertEqual(_stage_snapshot(db, sibling), before_sibling)
        self.assertEqual(len(TASK_SCOPED_TABLES), 12)

    def test_mirror_mismatch_and_missing_mirror_raise_delivery_state_conflict(self):
        store, db = self._new_store("mirror")
        sid = _create(store, "cable_loss")
        with _raw_conn(db, isolation_level=None) as raw:
            raw.execute("DROP TRIGGER stage_tasks_delivery_update")
            raw.execute(
                "UPDATE delivery_states SET delivery_status = 'PENDING_DELIVERY' "
                "WHERE stage_task_id = ?",
                (sid,),
            )
        before = _all_task_and_tombstone_rows(db)
        with self.assertRaises(ResumeStoreError) as conflict:
            store.retire_unfinished_task(sid)
        self.assertEqual(conflict.exception.reason_code, "delivery_state_conflict")
        self.assertEqual(_all_task_and_tombstone_rows(db), before)

        with _raw_conn(db, isolation_level=None) as raw:
            raw.execute("DELETE FROM delivery_states WHERE stage_task_id = ?", (sid,))
        with self.assertRaises(ResumeStoreError) as missing_mirror:
            store.retire_unfinished_task(sid)
        self.assertEqual(missing_mirror.exception.reason_code, "delivery_state_conflict")

    def test_measurement_complete_facts_rejected_even_with_measuring_delivery(self):
        from domain.resume.models import ResumeLifecycleState

        # A. 持久测量完成事实为真但无任何尝试（delivery 与生命周期均 MEASURING）。
        store, db = self._new_store("persisted-complete")
        sid = _create(store, "cable_loss")
        grid = _grid(sid, "cable_loss")
        _commit_full_grid(store, sid, "cable_loss", grid)
        with _connect(db) as conn:
            self.assertTrue(store._persisted_measurement_complete(conn, sid))
        summary = store.read_summary(sid)
        self.assertIs(summary.delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertIs(summary.resume_state, ResumeLifecycleState.MEASURING)
        before = _all_task_and_tombstone_rows(db)
        with self.assertRaises(ResumeStoreError) as caught_a:
            store.retire_unfinished_task(sid)
        self.assertEqual(caught_a.exception.reason_code, "measurement_already_complete")
        self.assertEqual(_all_task_and_tombstone_rows(db), before)

        # B. 最新尝试 outcome='completed'（即使点未齐）且 delivery 仍 MEASURING。
        store2, db2 = self._new_store("completed-attempt")
        sid2 = _create(store2, "amplifier")
        store2.save_attempt(
            sid2,
            AttemptRecord(
                stage_task_id=sid2,
                attempt_id=1,
                started_at=ROUND_STARTED,
                ended_at=ROUND_ENDED,
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        self.assertIs(
            store2.read_summary(sid2).delivery_status, TaskDeliveryStatus.MEASURING
        )
        self.assertIs(
            store2.read_summary(sid2).resume_state,
            ResumeLifecycleState.MEASUREMENT_COMPLETE,
        )
        before2 = _all_task_and_tombstone_rows(db2)
        with self.assertRaises(ResumeStoreError) as caught_b:
            store2.retire_unfinished_task(sid2)
        self.assertEqual(caught_b.exception.reason_code, "measurement_already_complete")
        self.assertEqual(_all_task_and_tombstone_rows(db2), before2)

        # C. 历史有 completed 尝试、后续又有 stopped 尝试且持久数据已完成：
        # 持久完成事实仍独立拒绝（不能只看最新尝试 outcome）。
        store3, db3 = self._new_store("history-completed")
        sid3 = _create(store3, "cable_loss")
        grid3 = _grid(sid3, "cable_loss")
        _commit_full_grid(store3, sid3, "cable_loss", grid3)
        store3.save_attempt(
            sid3,
            AttemptRecord(
                stage_task_id=sid3,
                attempt_id=1,
                started_at=ROUND_STARTED,
                ended_at=ROUND_ENDED,
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        _seed_attempt_with_interruption(
            store3, sid3, 2, AttemptOutcome.STOPPED, minute=12
        )
        self.assertIs(
            store3.read_summary(sid3).delivery_status, TaskDeliveryStatus.MEASURING
        )
        with self.assertRaises(ResumeStoreError) as caught_c:
            store3.retire_unfinished_task(sid3)
        self.assertEqual(caught_c.exception.reason_code, "measurement_already_complete")

    def test_publish_intents_pending_and_unresolved_rejected_and_source_no_status_filter(self):
        import ast
        import inspect

        from infrastructure.persistence import sqlite_resume_store as module

        for status in ("pending", "unresolved"):
            with self.subTest(status=status):
                store, db = self._new_store(f"intent-{status}")
                sid = _create(store, "cable_loss")
                with _raw_conn(db, isolation_level=None) as raw:
                    _insert_test_publish_intent(raw, sid, status)
                before = _all_task_and_tombstone_rows(db)
                with self.assertRaises(ResumeStoreError) as caught:
                    store.retire_unfinished_task(sid)
                self.assertEqual(caught.exception.reason_code, "publish_intent_exists")
                self.assertEqual(_all_task_and_tombstone_rows(db), before)

        import textwrap

        tree = ast.parse(
            textwrap.dedent(
                inspect.getsource(module.SqliteResumeStore._guard_retire_eligibility)
            )
        )
        joined_sql = " ".join(
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "publish_intents" in node.value
        )
        self.assertIn("COUNT(*)", joined_sql)
        self.assertIn("WHERE stage_task_id = ?", joined_sql)
        self.assertNotIn("status", joined_sql.lower())

    def test_tombstone_first_order_idempotency_no_writes_and_field_validation(self):
        store, db = self._new_store("tomb-first")
        sid = _create(store, "cable_loss")
        sibling = _create(store, "amplifier")
        _commit(store, sid, "cable_loss")
        op_id = store.retire_unfinished_task(sid, reason_code="stage_task_delete")
        tomb_before = _all_task_and_tombstone_rows(db)["retired_stage_task_ids"]

        # 幂等重试不调用 _ensure_integrity / _guard_retire_eligibility，不执行任何 DML，
        # 即使传入不同 reason_code 也返回首次 operation_id 且不改墓碑字段。
        statements = []
        real_open = store._open_rw_connection

        def spy_open(path_arg):
            inner = real_open(path_arg)
            inner.set_trace_callback(statements.append)
            return inner

        with patch.object(
            store,
            "_ensure_integrity",
            side_effect=AssertionError("幂等分支不得执行完整性守卫"),
        ), patch.object(
            store,
            "_guard_retire_eligibility",
            side_effect=AssertionError("幂等分支不得执行活动行守卫"),
        ), patch.object(store, "_open_rw_connection", side_effect=spy_open):
            again = store.retire_unfinished_task(sid, reason_code="another_reason")
            self.assertEqual(again, op_id)
        dml_statements = [
            stmt
            for stmt in statements
            if stmt.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(dml_statements, [], f"幂等分支不得执行 DML: {dml_statements}")
        self.assertEqual(
            _all_task_and_tombstone_rows(db)["retired_stage_task_ids"], tomb_before
        )

        with _connect(db) as conn:
            base_row = dict(
                conn.execute(
                    "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?",
                    (sid,),
                ).fetchone()
            )
        bad_variants = [
            {"original_created_at": ""},
            {"original_created_at": None},
            {"retired_at": ""},
            {"delete_operation_id": ""},
            {"reason_code": "   "},
            {"audit_digest": "a" * 63},
            {"audit_digest": "A" * 64},
            {"audit_digest": "g" * 64},
            {"run_id": "20261223T099999Z_otherid"},
            {"stage": "amplifier"},
        ]
        for overrides in bad_variants:
            with self.subTest(overrides=overrides):
                forged = {**base_row, **overrides}
                real_open_rw = store._open_rw_connection

                def open_with_bad(path_arg, forged=forged):
                    inner = real_open_rw(path_arg)

                    def exec_proxy(sql, *a, **kw):
                        result = inner.execute(sql, *a, **kw)
                        if (
                            isinstance(sql, str)
                            and "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?" in sql
                        ):
                            class _One:
                                def fetchone(self_inner):
                                    return forged

                            return _One()
                        return result

                    return _ConnectionMethodProxy(inner, exec_proxy)

                before_all = _all_task_and_tombstone_rows(db)
                with patch.object(
                    store, "_open_rw_connection", side_effect=open_with_bad
                ):
                    with self.assertRaises(ResumeStoreError) as bad_err:
                        store.retire_unfinished_task(sid)
                self.assertEqual(
                    bad_err.exception.reason_code, "tombstone_identity_conflict"
                )
                self.assertEqual(_all_task_and_tombstone_rows(db), before_all)

        # 不存在目标行且无墓碑：stage_task_not_found；库文件本身不存在也不建库。
        missing_sid = build_stage_task_id("20261223T099999Z_missing", "cable_loss")
        with self.assertRaises(ResumeStoreError) as nf:
            store.retire_unfinished_task(missing_sid)
        self.assertEqual(nf.exception.reason_code, "stage_task_not_found")

        store2, db2 = self._new_store("missing-db-file")
        sid2 = _create(store2, "cable_loss")
        with _raw_conn(db2, isolation_level=None) as raw:
            raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db2.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{db2}{suffix}").unlink(missing_ok=True)
        self.assertFalse(db2.exists())
        with self.assertRaises(ResumeStoreError) as file_nf:
            store2.retire_unfinished_task(sid2)
        self.assertEqual(file_nf.exception.reason_code, "stage_task_not_found")
        self.assertFalse(db2.exists(), "原语不得在删除失败时新建空库文件")

        with _connect(db) as conn:
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM stage_tasks WHERE stage_task_id = ?", (sibling,)
                ).fetchone()
            )

    def test_create_task_anti_reuse_unique_and_new_run_same_stage_succeeds(self):
        store, db = self._new_store("reuse")
        sid = _create(store, "cable_loss")
        store.retire_unfinished_task(sid)
        for created in (CREATED_AT, "2026-12-26T00:00:00Z"):
            with self.assertRaises(ResumeStoreError) as reuse:
                store.create_task(
                    CreateResumeTaskRequest(
                        identity=StageTaskIdentity.create(RUN_ID, "cable_loss"),
                        grid=_grid(sid, "cable_loss"),
                        created_at=created,
                        frozen_documents=(_config_document(sid),),
                    )
                )
            self.assertEqual(reuse.exception.reason_code, "stage_task_id_retired")
        with _connect(db) as conn:
            idx_rows = conn.execute("PRAGMA index_list(stage_tasks)").fetchall()
            unique_indexes = [r for r in idx_rows if int(r[2]) == 1]
            cols_sets = [
                tuple(
                    info[2]
                    for info in conn.execute(
                        f"PRAGMA index_info({r[1]})"
                    ).fetchall()
                )
                for r in unique_indexes
            ]
        self.assertIn(("run_id", "stage"), cols_sets)

        new_sid = _create(store, "cable_loss", run_id="20261226T000000Z_newrun")
        self.assertEqual(store.read_summary(new_sid).identity.stage_task_id, new_sid)

    def test_rich_child_tables_counts_and_audit_digest_and_tombstone_columns(self):
        from domain.resume.models import TASK_SCOPED_TABLES

        store, db = self._new_store("rich-counts")
        sid = _create(store, "cable_loss")
        grid = _grid(sid, "cable_loss")
        for freq, path in ((1.0, "path1"), (1.0, "path2"), (2.0, "path1")):
            _commit_cable_coordinate(store, sid, freq, path)
        _seed_attempt_with_interruption(store, sid, 1, AttemptOutcome.STOPPED, minute=20)
        _seed_attempt_with_interruption(store, sid, 2, AttemptOutcome.STOPPED, minute=21)
        store.save_recovery(
            sid,
            RecoveryRecord(
                stage_task_id=sid,
                attempt_id=2,
                resumed_at="2026-12-23T02:22:00Z",
                start_position=ResumeStartPosition(
                    stage_task_id=sid,
                    stage="cable_loss",
                    scan_round=1,
                    path="path1",
                    frequency_ghz=1.0,
                    power_dbm=None,
                    target_input_dbm=None,
                    reason="next_incomplete_path_frequency",
                ),
                explicit_continue=True,
                safety_check_id="s14d-check",
            ),
        )
        self.assertTrue(grid.planned_points_total >= 4)

        sibling = _create(store, "driver_mapping")
        _commit(store, sibling, "driver_mapping")
        sibling_before = _stage_snapshot(db, sibling)
        sibling_detail_before = store.load_task(sibling)

        counts_before = {}
        with _connect(db) as conn:
            for table in TASK_SCOPED_TABLES:
                counts_before[table] = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                        (sid,),
                    ).fetchone()[0]
                )
            created_before = conn.execute(
                "SELECT created_at FROM stage_tasks WHERE stage_task_id = ?", (sid,)
            ).fetchone()[0]
        self.assertEqual(counts_before["points"], 3)
        self.assertEqual(counts_before["attempts"], 2)
        self.assertGreater(counts_before["interruptions"], 0)
        self.assertGreater(counts_before["recoveries"], 0)

        op_id = store.retire_unfinished_task(sid)
        for table in TASK_SCOPED_TABLES:
            remaining = [
                row
                for row in _raw_table_dicts(db, table)
                if row.get("stage_task_id") == sid
            ]
            self.assertEqual(remaining, [], f"{table} 不应残留目标行")

        with _connect(db) as conn:
            cursor = conn.execute(
                "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?", (sid,)
            )
            cols = tuple(item[0] for item in cursor.description)
            tomb_row = cursor.fetchone()
        self.assertEqual(
            cols,
            (
                "stage_task_id",
                "run_id",
                "stage",
                "original_created_at",
                "retired_at",
                "delete_operation_id",
                "reason_code",
                "audit_digest",
            ),
        )
        tomb = dict(tomb_row)
        self.assertEqual(tomb["stage_task_id"], sid)
        self.assertEqual(tomb["original_created_at"], created_before)
        self.assertEqual(tomb["retired_at"], "2026-12-24T12:30:00Z")
        self.assertNotEqual(tomb["original_created_at"], tomb["retired_at"])
        self.assertEqual(tomb["delete_operation_id"], op_id)
        self.assertEqual(tomb["reason_code"], "unfinished_stage_retired")

        audit_input = {
            "stage_task_id": sid,
            "run_id": tomb["run_id"],
            "stage": tomb["stage"],
            "measurement_type": "cable_loss",
            "formal_result_schema_version": "1.0",
            "original_created_at": created_before,
            "delivery_status": "MEASURING",
            "retired_at": tomb["retired_at"],
            "delete_operation_id": op_id,
            "reason_code": tomb["reason_code"],
            "deleted_row_counts": {k: counts_before[k] for k in TASK_SCOPED_TABLES},
        }
        expected_digest = hashlib.sha256(
            json.dumps(
                audit_input,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(tomb["audit_digest"], expected_digest)
        self.assertEqual(_stage_snapshot(db, sibling), sibling_before)
        self.assertEqual(store.load_task(sibling), sibling_detail_before)

    def test_midway_failure_injection_points_and_exception_types_roll_back(self):
        child_tables = [t for t in TASK_SCOPED_TABLES if t != "stage_tasks"]
        self.assertEqual(len(child_tables), 11)
        self.assertEqual(child_tables[0], "points")
        self.assertEqual(child_tables[4], "frozen_documents")
        self.assertEqual(child_tables[10], "publish_intents")
        injection_points = (
            ("after_child_1_points", "DELETE FROM points WHERE stage_task_id = ?"),
            (
                "after_child_5_frozen_documents",
                "DELETE FROM frozen_documents WHERE stage_task_id = ?",
            ),
            (
                "after_child_11_publish_intents",
                "DELETE FROM publish_intents WHERE stage_task_id = ?",
            ),
            ("after_stage_tasks_delete", "DELETE FROM stage_tasks WHERE stage_task_id = ?"),
            ("after_tombstone_insert", "INSERT INTO retired_stage_task_ids"),
        )
        case_idx = 0
        for label, needle in injection_points:
            for exc_factory in (
                lambda: RuntimeError("injected failure"),
                lambda: sqlite3.OperationalError("injected failure"),
            ):
                case_idx += 1
                with self.subTest(
                    point=label, exc=exc_factory().__class__.__name__
                ):
                    store, db = self._new_store(f"rollback-{case_idx}")
                    sid = _create(store, "cable_loss")
                    sibling = _create(store, "driver_mapping")
                    _commit_cable_coordinate(store, sid, 1.0, "path1")
                    _commit_cable_coordinate(store, sid, 2.0, "path1")
                    _seed_attempt_with_interruption(
                        store, sid, 1, AttemptOutcome.STOPPED, minute=31
                    )
                    store.save_recovery(
                        sid,
                        RecoveryRecord(
                            stage_task_id=sid,
                            attempt_id=1,
                            resumed_at="2026-12-23T02:31:40Z",
                            start_position=ResumeStartPosition(
                                stage_task_id=sid,
                                stage="cable_loss",
                                scan_round=1,
                                path="path1",
                                frequency_ghz=1.0,
                                power_dbm=None,
                                target_input_dbm=None,
                                reason="next_incomplete_path_frequency",
                            ),
                            explicit_continue=True,
                            safety_check_id="s14d-rb",
                        ),
                    )
                    _commit(store, sibling, "driver_mapping")
                    before_all = _all_task_and_tombstone_rows(db)
                    before_sibling_detail = store.load_task(sibling)

                    real_open = store._open_rw_connection
                    triggered = {"count": 0}

                    def open_inject(
                        path_arg,
                        needle=needle,
                        exc_factory=exc_factory,
                        triggered=triggered,
                    ):
                        inner = real_open(path_arg)

                        def exec_proxy(sql, *a, **kw):
                            result = inner.execute(sql, *a, **kw)
                            if (
                                isinstance(sql, str)
                                and needle in sql
                                and triggered["count"] == 0
                            ):
                                triggered["count"] += 1
                                raise exc_factory()
                            return result

                        return _ConnectionMethodProxy(inner, exec_proxy)

                    with patch.object(
                        store, "_open_rw_connection", side_effect=open_inject
                    ):
                        with self.assertRaises(ResumeStoreError) as caught_tx:
                            store.retire_unfinished_task(sid)
                    self.assertTrue(caught_tx.exception.reason_code)
                    self.assertIsNotNone(caught_tx.exception.__cause__)
                    self.assertEqual(
                        triggered["count"], 1, f"注入点未触达: {label}"
                    )
                    self.assertEqual(_all_task_and_tombstone_rows(db), before_all)
                    self.assertEqual(
                        store.load_task(sibling), before_sibling_detail
                    )

        # 提交前注入（所有 DELETE 与墓碑 INSERT 完成后、COMMIT 前）。
        store, db = self._new_store("rollback-precommit")
        sid = _create(store, "cable_loss")
        _commit_cable_coordinate(store, sid, 1.0, "path1")
        before_all = _all_task_and_tombstone_rows(db)
        real_verify = store._verify_retire_postconditions

        def fail_after_postcheck(*args, **kwargs):
            real_verify(*args, **kwargs)
            raise sqlite3.OperationalError("injected right before commit")

        with patch.object(
            store, "_verify_retire_postconditions", side_effect=fail_after_postcheck
        ):
            with self.assertRaises(ResumeStoreError) as caught_precommit:
                store.retire_unfinished_task(sid)
        self.assertTrue(caught_precommit.exception.reason_code)
        self.assertIsInstance(
            caught_precommit.exception.__cause__, sqlite3.OperationalError
        )
        self.assertEqual(_all_task_and_tombstone_rows(db), before_all)
        op_id = store.retire_unfinished_task(sid)
        self.assertTrue(op_id)
        self.assertEqual(
            len(_all_task_and_tombstone_rows(db)["retired_stage_task_ids"]), 1
        )

    def test_subprocess_crash_before_commit_leaves_no_partial_delete_and_retry_succeeds(self):
        import subprocess
        import sys

        for label, crash_sql in (
            ("after-stage-delete", "DELETE FROM stage_tasks WHERE stage_task_id = ?"),
            ("after-tombstone-insert", "INSERT INTO retired_stage_task_ids"),
        ):
            with self.subTest(crash_point=label):
                sub_root = self.root / f"crash-{label}"
                db = sub_root / "resume.sqlite3"
                db.parent.mkdir(parents=True, exist_ok=True)
                store = SqliteResumeStore(db, journal_mode="WAL", synchronous="FULL")
                sid = _create(store, "cable_loss")
                sibling = _create(store, "amplifier")
                _commit_cable_coordinate(store, sid, 1.0, "path1")
                _commit_cable_coordinate(store, sid, 2.0, "path1")
                _commit(store, sibling, "amplifier", frequency=1.0)
                before = _all_task_and_tombstone_rows(db)
                repo_root = str(Path(__file__).resolve().parents[1])
                code = (
                    "import sys; "
                    f"sys.path.insert(0, {repo_root!r}); "
                    "from tests.test_resume_store import _run_retire_crash_child; "
                    "_run_retire_crash_child(sys.argv[1], sys.argv[2], sys.argv[3])"
                )
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", code, str(db), sid, crash_sql],
                    cwd=repo_root,
                    capture_output=True,
                    timeout=60,
                )
                self.assertEqual(
                    proc.returncode,
                    23,
                    f"子进程未按预期在提交前硬退出: {proc.returncode}\n"
                    f"{proc.stderr.decode('utf-8', errors='replace')}",
                )
                after_crash = _all_task_and_tombstone_rows(db)
                self.assertEqual(
                    after_crash, before, f"{label}: 崩溃后存在半删行或残留墓碑"
                )
                self.assertEqual(store.read_summary(sid).identity.stage_task_id, sid)
                op_id = store.retire_unfinished_task(sid)
                self.assertTrue(op_id)
                self.assertEqual(
                    len(_all_task_and_tombstone_rows(db)["retired_stage_task_ids"]), 1
                )
                with _connect(db) as conn:
                    for table in TASK_SCOPED_TABLES:
                        left = conn.execute(
                            f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                            (sid,),
                        ).fetchone()[0]
                        self.assertEqual(left, 0, f"{table} 重试后残留目标行")

    def test_version_drift_and_corrupt_schema_map_to_resume_store_error(self):
        from infrastructure.persistence import resume_schema

        for bad_version in ("1", "2", "99"):
            with self.subTest(bad_version=bad_version):
                store, db = self._new_store(f"ver-{bad_version}")
                sid = _create(store, "cable_loss")
                before = _all_task_and_tombstone_rows(db)
                with _raw_conn(db, isolation_level=None) as raw:
                    raw.execute(
                        "UPDATE resume_meta SET value = ? WHERE key = 'schema_version'",
                        (bad_version,),
                    )
                with self.assertRaises(ResumeStoreError) as caught:
                    store.retire_unfinished_task(sid)
                self.assertEqual(
                    caught.exception.reason_code, "schema_version_unsupported"
                )
                self.assertEqual(
                    _all_task_and_tombstone_rows(db)["retired_stage_task_ids"], ()
                )
                # 除版本值外其余行未变。
                after = _all_task_and_tombstone_rows(db)
                for table in (*TASK_SCOPED_TABLES, "retired_stage_task_ids"):
                    self.assertEqual(after[table], before[table])
                with _raw_conn(db, isolation_level=None) as raw:
                    raw.execute(
                        "UPDATE resume_meta SET value = ? WHERE key = 'schema_version'",
                        (resume_schema.RESUME_SCHEMA_VERSION,),
                    )

        # 墓碑表缺失（schema 不完整）写前拒绝。
        store, db = self._new_store("missing-tomb-table")
        sid = _create(store, "cable_loss")
        with _raw_conn(db, isolation_level=None) as raw:
            raw.execute("DROP TABLE retired_stage_task_ids")
        before = _all_task_and_tombstone_rows(db)
        with self.assertRaises(ResumeStoreError):
            store.retire_unfinished_task(sid)
        self.assertEqual(_all_task_and_tombstone_rows(db), before)

    def test_injected_integrity_failure_rejects_with_store_error_and_zero_write(self):
        store, db = self._new_store("integrity-fail")
        sid = _create(store, "cable_loss")
        before = _all_task_and_tombstone_rows(db)
        with patch.object(
            store,
            "_ensure_integrity",
            side_effect=ResumeStoreCorruptionError("injected integrity failure"),
        ):
            with self.assertRaises(ResumeStoreError) as caught:
                store.retire_unfinished_task(sid)
        self.assertIsInstance(caught.exception, ResumeStoreCorruptionError)
        self.assertEqual(_all_task_and_tombstone_rows(db), before)

        with patch.object(
            store,
            "_ensure_integrity",
            side_effect=sqlite3.DatabaseError("injected database read error"),
        ):
            with self.assertRaises(ResumeStoreError) as caught_db:
                store.retire_unfinished_task(sid)
        self.assertEqual(caught_db.exception.reason_code, "store_read_error")
        self.assertEqual(_all_task_and_tombstone_rows(db), before)

    def test_active_attempt_unresolved_then_lease_reconcile_then_delete_succeeds(self):
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership

        ownership = ResumeSessionOwnership(self.root / "runs")
        store, db = self._new_store("active-reconcile")
        run_id = RUN_ID
        sid = _create(store, "cable_loss")
        store.save_attempt(
            sid,
            AttemptRecord(
                stage_task_id=sid,
                attempt_id=1,
                started_at=ROUND_STARTED,
                ended_at=None,
                outcome=AttemptOutcome.ACTIVE,
            ),
        )
        active_before = store.load_task(sid).attempts
        self.assertEqual(len(active_before), 1)
        self.assertIs(active_before[0].outcome, AttemptOutcome.ACTIVE)
        before_rows = _all_task_and_tombstone_rows(db)

        # 原语拒绝未核清 ACTIVE，且不自行关闭/改写尝试行，不写墓碑。
        with self.assertRaises(ResumeStoreError) as caught:
            store.retire_unfinished_task(sid)
        self.assertEqual(caught.exception.reason_code, "active_attempt_unresolved")
        self.assertEqual(_all_task_and_tombstone_rows(db), before_rows)
        attempts_after_reject = store.load_task(sid).attempts
        self.assertEqual(attempts_after_reject, active_before)
        self.assertIs(
            attempts_after_reject[0].outcome, AttemptOutcome.ACTIVE
        )

        # 合法测量租约持有者取得会话后由凭证机制独立重整为 INTERRUPTED；释放锁后再删成功。
        with ownership.session(run_id, store) as lease:
            self.assertEqual(len(lease.reconciled_attempts), 1)
            self.assertIs(
                lease.reconciled_attempts[0].outcome, AttemptOutcome.INTERRUPTED
            )
            # 租约仍持有时原语拒绝 ACTIVE 已核清但会话仍活动由服务守卫把关；
            # 此处原语在退出锁后执行，先确认 ACTIVE 已不在 attempts 中。
        attempts_after_lease = store.load_task(sid).attempts
        self.assertEqual(len(attempts_after_lease), 1)
        self.assertIs(attempts_after_lease[0].outcome, AttemptOutcome.INTERRUPTED)
        self.assertFalse(attempts_after_lease[0].interruption.time_known)
        self.assertFalse(attempts_after_lease[0].interruption.reason_known)

        op_id = store.retire_unfinished_task(sid)
        self.assertTrue(op_id)
        tombstones = _all_task_and_tombstone_rows(db)["retired_stage_task_ids"]
        self.assertEqual(len(tombstones), 1)
        self.assertEqual(dict(tombstones[0])["reason_code"], "unfinished_stage_retired")

    def test_tombstone_active_coexistence_and_input_validation_rejected(self):
        store, db = self._new_store("coexist")
        sid = _create(store, "cable_loss")
        # 保存活动行完整快照供并存注入使用。
        with _connect(db) as conn:
            task_row = dict(
                conn.execute(
                    "SELECT * FROM stage_tasks WHERE stage_task_id = ?", (sid,)
                ).fetchone()
            )
            mirror_row = dict(
                conn.execute(
                    "SELECT * FROM delivery_states WHERE stage_task_id = ?", (sid,)
                ).fetchone()
            )
        store.retire_unfinished_task(sid)
        tomb_before = _all_task_and_tombstone_rows(db)["retired_stage_task_ids"]

        # 伪造并存：把活动行与镜像行插回（绕过 stage_tasks 删除触发器只清子表后回插行）。
        with _raw_conn(db, isolation_level=None) as raw:
            cols_t = ", ".join(task_row.keys())
            raw.execute(
                f"INSERT INTO stage_tasks ({cols_t}) VALUES ({', '.join('?' for _ in task_row)})",
                tuple(task_row.values()),
            )
            raw.execute(
                "DELETE FROM delivery_states WHERE stage_task_id = ?", (sid,)
            )
            raw.execute(
                f"INSERT INTO delivery_states ({', '.join(mirror_row.keys())}) VALUES ({', '.join('?' for _ in mirror_row)})",
                tuple(mirror_row.values()),
            )
        coexist_before = _all_task_and_tombstone_rows(db)
        with self.assertRaises(ResumeStoreError) as caught:
            store.retire_unfinished_task(sid)
        self.assertEqual(caught.exception.reason_code, "tombstone_active_conflict")
        self.assertEqual(_all_task_and_tombstone_rows(db), coexist_before)
        self.assertEqual(
            _all_task_and_tombstone_rows(db)["retired_stage_task_ids"], tomb_before
        )

        for bad_reason in ("", "   ", " leading", "trailing ", None):
            with self.subTest(bad_reason=bad_reason):
                with self.assertRaises(ResumeStoreError) as r_err:
                    store.retire_unfinished_task(sid, reason_code=bad_reason)
                self.assertEqual(r_err.exception.reason_code, "invalid_reason_code")
        for bad_sid in ("not-a-stage-task-id", "badrun:unknown_stage"):
            with self.subTest(bad_sid=bad_sid):
                with self.assertRaises(ResumeStoreError) as s_err:
                    store.retire_unfinished_task(bad_sid)
                self.assertEqual(s_err.exception.reason_code, "invalid_stage_task_id")
        self.assertEqual(_all_task_and_tombstone_rows(db), coexist_before)

    def test_b2_sqlite_errors_in_body_and_precheck_become_resume_store_error_and_roll_back(self):
        """B2：事务体内/预检 sqlite3.OperationalError、DatabaseError 统一转 ResumeStoreError 且全表回滚。"""

        def make_proxy_exec(real_open, match_sql, exc_factory, counter):
            def open_inject(path_arg):
                inner = real_open(path_arg)

                def exec_proxy(sql, *a, **kw):
                    if (
                        isinstance(sql, str)
                        and match_sql in sql
                        and counter["count"] == 0
                    ):
                        counter["count"] += 1
                        raise exc_factory()
                    return inner.execute(sql, *a, **kw)

                return _ConnectionMethodProxy(inner, exec_proxy)

            return open_inject

        scenarios = [
            ("child_delete_operational", "DELETE FROM points WHERE stage_task_id = ?", lambda: sqlite3.OperationalError("injected SQLITE_IOERR mid-delete")),
            ("tombstone_insert_database", "INSERT INTO retired_stage_task_ids", lambda: sqlite3.DatabaseError("injected database write failure")),
            ("body_integrity_database", "SELECT stage_task_id, kind, sha256, byte_size, body", lambda: sqlite3.DatabaseError("injected database integrity read failure")),
        ]
        for label, needle, exc_factory in scenarios:
            with self.subTest(label=label):
                store, db = self._new_store(f"b2-sqlite-{label}")
                sid = _create(store, "cable_loss")
                sibling = _create(store, "driver_mapping")
                _commit(store, sid, "cable_loss")
                _commit(store, sibling, "driver_mapping")
                before_all = _all_task_and_tombstone_rows(db)
                sibling_before = store.load_task(sibling)
                counter = {"count": 0}
                real_open = store._open_rw_connection

                open_inject = make_proxy_exec(real_open, needle, exc_factory, counter)
                with patch.object(store, "_open_rw_connection", side_effect=open_inject):
                    with self.assertRaises(ResumeStoreError) as caught:
                        store.retire_unfinished_task(sid)
                self.assertEqual(counter["count"], 1, f"{label}: 注入点未触达")
                self.assertTrue(isinstance(caught.exception.reason_code, str) and caught.exception.reason_code.strip())
                self.assertIsInstance(caught.exception.__cause__, sqlite3.Error)
                self.assertEqual(_all_task_and_tombstone_rows(db), before_all)
                self.assertEqual(store.load_task(sibling), sibling_before)

        # 真正 COMMIT 阶段失败（_transaction 的 with connection: 退出提交失败）：统一转换且整体回滚。
        store_commit, db_commit = self._new_store("b2-sqlite-commit")
        sid_commit = _create(store_commit, "cable_loss")
        _commit(store_commit, sid_commit, "cable_loss")
        before_commit = _all_task_and_tombstone_rows(db_commit)
        commit_counter = {"count": 0}
        real_open_commit = store_commit._open_rw_connection

        class _CommitFailProxy(_ConnectionMethodProxy):
            def __exit__(self, exc_type, exc, tb):
                if exc_type is None and commit_counter["count"] == 0:
                    commit_counter["count"] += 1
                    self._connection.rollback()
                    raise sqlite3.OperationalError("injected COMMIT failure")
                return super().__exit__(exc_type, exc, tb)

        def open_commit_fail_real(path_arg):
            inner = real_open_commit(path_arg)
            proxy = _CommitFailProxy(inner, lambda sql, *a, **kw: inner.execute(sql, *a, **kw))
            return proxy

        with patch.object(store_commit, "_open_rw_connection", side_effect=open_commit_fail_real):
            with self.assertRaises(ResumeStoreError) as commit_caught:
                store_commit.retire_unfinished_task(sid_commit)
        self.assertEqual(commit_counter["count"], 1, "COMMIT 阶段注入点未触达")
        self.assertTrue(commit_caught.exception.reason_code)
        self.assertIsInstance(commit_caught.exception.__cause__, sqlite3.OperationalError)
        self.assertEqual(_all_task_and_tombstone_rows(db_commit), before_commit)

        # 预检打开阶段 _open_ro_uri 抛 OperationalError（非事务体内）同样不裸漏 sqlite3.Error。
        store2, db2 = self._new_store("b2-precheck-open")
        sid2 = _create(store2, "cable_loss")
        before2 = _all_task_and_tombstone_rows(db2)
        precheck_open = {"count": 0}

        def ro_inject(*args, **kwargs):
            precheck_open["count"] += 1
            raise sqlite3.OperationalError("injected ro precheck failure")

        with patch.object(store2, "_open_ro_uri", side_effect=ro_inject):
            with self.assertRaises(ResumeStoreError) as precheck_caught:
                store2.retire_unfinished_task(sid2)
        self.assertEqual(precheck_open["count"], 1)
        self.assertTrue(precheck_caught.exception.reason_code)
        self.assertIsInstance(precheck_caught.exception.__cause__, sqlite3.OperationalError)
        self.assertEqual(_all_task_and_tombstone_rows(db2), before2)

    def test_p2b_and_domain_corrupt_fields_normalize_to_store_corruption_and_keep_scene(self):
        """P2b / 域损坏：SQL CHECK 可放行的域非法 JSON 分别触发 ResumeContractError/TypeError/KeyError 并归一。"""

        def insert_bad_protection(raw, sid):
            raw.execute(
                "INSERT INTO protection_states (stage_task_id, triggered, active, "
                "operator_cleared, trigger_reason, triggered_round, "
                "triggered_point_json, updated_at) VALUES (?, 1, 1, 0, 'corrupt', 1, ?, ?)",
                (sid, json.dumps({"stage_task_id": sid}), CREATED_AT),
            )
            return (
                "DELETE FROM protection_states WHERE stage_task_id = ?",
                (sid,),
            )

        # 三个夹具均为 SQL CHECK（仅约束 length(json)>0 等）允许落库的域非法内容，
        # 在守卫段自然抛出 ResumeContractError / TypeError / KeyError（非 mock 注入异常类型）。
        cases = [
            (
                "p2b_completed_paths_path9_contract_error",
                "UPDATE completion_markers SET completed_paths_json = ? WHERE stage_task_id = ?",
                lambda sid: ('["path9"]', sid),
                ResumeContractError,
            ),
            (
                "completed_paths_scalar_type_error",
                "UPDATE completion_markers SET completed_paths_json = ? WHERE stage_task_id = ?",
                lambda sid: ("123", sid),
                TypeError,
            ),
            (
                "triggered_point_missing_field_key_error",
                "CUSTOM_PROTECTION",
                insert_bad_protection,
                KeyError,
            ),
        ]

        for label, sql_template, param_factory, cause_type in cases:
            with self.subTest(case=label):
                store, db = self._new_store(f"p2b-{label}")
                sid = _create(store, "cable_loss")
                sibling = _create(store, "driver_mapping")
                _commit(store, sibling, "driver_mapping")
                # 正对照：同样种子的干净目标在隔离库中可删，证明拒删非夹具本身不可删。
                control_store, _control_db = self._new_store(f"p2b-control-{label}")
                control_sid = _create(control_store, "cable_loss")
                self.assertTrue(control_store.retire_unfinished_task(control_sid))

                original_json = None
                with _raw_conn(db, isolation_level=None) as raw:
                    if sql_template == "CUSTOM_PROTECTION":
                        undo_sql, undo_args = param_factory(raw, sid)
                    else:
                        original_json = raw.execute(
                            "SELECT completed_paths_json FROM completion_markers WHERE stage_task_id = ?",
                            (sid,),
                        ).fetchone()[0]
                        raw.execute(sql_template, param_factory(sid))
                        undo_sql = None
                        undo_args = None

                before_all = _all_task_and_tombstone_rows(db)
                sibling_before = store.load_task(sibling)
                with self.assertRaises(ResumeStoreError) as caught:
                    store.retire_unfinished_task(sid)
                self.assertIsInstance(caught.exception, ResumeStoreCorruptionError)
                self.assertEqual(caught.exception.reason_code, "store_corrupt")
                self.assertIsInstance(caught.exception.__cause__, cause_type)
                self.assertEqual(_all_task_and_tombstone_rows(db), before_all)
                self.assertEqual(store.load_task(sibling), sibling_before)

                # 恢复合法域内容后同一库删除成功，证明拒删确由域损坏触发且零残留写入。
                with _raw_conn(db, isolation_level=None) as raw:
                    if undo_sql is not None:
                        raw.execute(undo_sql, undo_args)
                    else:
                        raw.execute(sql_template, (original_json, sid))
                op_id = store.retire_unfinished_task(sid)
                self.assertTrue(op_id)
                with _connect(db) as check_conn:
                    left_tasks = check_conn.execute(
                        "SELECT COUNT(*) FROM stage_tasks WHERE stage_task_id = ?",
                        (sid,),
                    ).fetchone()[0]
                    left_tombs = check_conn.execute(
                        "SELECT COUNT(*) FROM retired_stage_task_ids WHERE stage_task_id = ?",
                        (sid,),
                    ).fetchone()[0]
                self.assertEqual(left_tasks, 0)
                self.assertEqual(left_tombs, 1)


def _raw_table_dicts(db_path, table):
    with _connect(db_path) as connection:
        return [
            dict(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()
        ]


class AmplifierS24StoreContractTests(unittest.TestCase):
    """S2.4 主功放存储守卫：跨轮选轮、并集进度、保护阻断与完成独立复核。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = _store(self._tmp.name)
        self.database = Path(self._tmp.name) / "resume.sqlite3"
        self.sid = build_stage_task_id(RUN_ID, "amplifier")
        self.grid = _grid(
            self.sid,
            "amplifier",
            frequencies=(1.0, 2.0),
            powers=(0.0, 10.0, 20.0),
        )
        _create(self.store, "amplifier", grid=self.grid)

    def _commit_freq_round(
        self, scan_round, frequency, powers=(0.0, 10.0, 20.0), *, closed=True, gain=20.0
    ):
        closed_freqs = (frequency,) if closed else ()
        markers = CompletionMarkers(
            stage_task_id=self.sid,
            scan_round=scan_round,
            completed_frequencies=closed_freqs,
        )
        powers_tuple = tuple(powers)
        result = None
        for index, power in enumerate(powers_tuple):
            is_last = index == len(powers_tuple) - 1
            status = (
                ScanRoundStatus.COMPLETED
                if (is_last and closed)
                else ScanRoundStatus.IN_PROGRESS
            )
            rnd = ScanRound(
                stage_task_id=self.sid,
                scan_round=scan_round,
                status=status,
                started_at=ROUND_STARTED,
                ended_at=ROUND_ENDED if status is ScanRoundStatus.COMPLETED else None,
            )
            result = self.store.commit_point(
                self.sid,
                _point(
                    self.sid,
                    "amplifier",
                    scan_round=scan_round,
                    frequency=frequency,
                    power_dbm=power,
                    values={
                        "target_input_power_dbm": float(power),
                        "input_power_dut_dbm": float(power),
                        "output_power_dut_dbm": float(power) + gain,
                        "gain_db": gain,
                    },
                ),
                markers=markers,
                scan_round=rnd,
            )
        return result

    def test_cross_frequency_formal_rounds_and_progress_union(self):
        # 轮 1 闭合频点 1.0；轮 2 闭合频点 2.0（跨轮正式曲线覆盖）
        self._commit_freq_round(1, 1.0)
        self.assertIsNone(self.store.load_task(self.sid).formal_result_round)
        self.assertEqual(
            self.store.read_progress(self.sid).committed_valid_points, 3
        )
        with self.assertRaises(ResumeStoreError):
            self.store.read_formal_result_round(self.sid)
        self._commit_freq_round(2, 2.0, gain=18.0)
        formal_by_freq = self.store.read_formal_result_rounds(self.sid)
        self.assertEqual({f: r.scan_round for f, r in formal_by_freq.items()}, {1.0: 1, 2.0: 2})
        self.assertEqual(self.store.read_formal_result_round(self.sid).scan_round, 2)
        self.assertEqual(
            self.store.read_formal_result_round(self.sid, frequency_ghz=1.0).scan_round, 1
        )
        progress = self.store.read_progress(self.sid)
        self.assertEqual(progress.committed_valid_points, 6)
        self.assertEqual(progress.planned_points_total, 6)

        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=self.sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        detail = self.store.load_task(self.sid)
        self.assertIsNotNone(detail.formal_result_round)

    def test_in_progress_round_replaces_old_closed_for_progress_and_blocks_complete(self):
        self._commit_freq_round(1, 1.0)
        self.assertEqual(self.store.read_progress(self.sid).committed_valid_points, 3)
        self.assertEqual(self.store.read_progress(self.sid).valid_frequencies, (1.0,))
        # 频点 1 开启新一轮重扫：只提交 1 点后，旧轮 3 点被替代，进度并集变为 1 点
        self._commit_freq_round(2, 1.0, powers=(0.0,), closed=False)
        progress = self.store.read_progress(self.sid)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(progress.valid_frequencies, ())
        self.assertLessEqual(progress.committed_valid_points, progress.planned_points_total)
        # 旧轮 3 点在库内仍只读可查看，但发布被当前未完成轮拒绝
        detail = self.store.load_task(self.sid)
        self.assertEqual(
            sum(1 for p in detail.points if p.point.scan_round == 1 and p.point.frequency_ghz == 1.0),
            3,
        )
        decision = self.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=self.sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "persisted_measurement_incomplete")

    def test_active_protection_blocks_point_commit_and_closed_round_rejects_new_writes(self):
        self._commit_freq_round(1, 1.0, powers=(0.0,), closed=False)
        self.store.save_protection(
            self.sid,
            ProtectionRecord(
                stage_task_id=self.sid,
                triggered=True,
                active=True,
                trigger_reason="DUT 输入功率保护",
                triggered_round=1,
                triggered_point=_point(self.sid, "amplifier", power_dbm=10.0).point,
            ),
        )
        before = _stage_snapshot(self.database, self.sid)
        with self.assertRaises(ResumeStoreError) as caught:
            self._commit_freq_round(2, 1.0, powers=(10.0,), closed=False)
        self.assertEqual(caught.exception.reason_code, "protection_active")
        self.assertEqual(_stage_snapshot(self.database, self.sid), before)

        # 操作者显式清除保护后允许新轮次提交；闭合后新点拒写、同点幂等重试允许
        self.store.save_protection(
            self.sid,
            ProtectionRecord(
                stage_task_id=self.sid,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="DUT 输入功率保护",
                triggered_round=1,
                triggered_point=_point(self.sid, "amplifier", power_dbm=10.0).point,
                cleared_at=ROUND_ENDED,
            ),
        )
        self._commit_freq_round(2, 1.0)
        closed_dup = self.store.commit_point(
            self.sid,
            _point(self.sid, "amplifier", scan_round=2, frequency=1.0, power_dbm=0.0),
            markers=CompletionMarkers(
                stage_task_id=self.sid, scan_round=2, completed_frequencies=(1.0,)
            ),
            scan_round=_round(self.sid, scan_round=2, ended=True),
        )
        self.assertFalse(closed_dup.accepted)
        self.assertTrue(closed_dup.idempotent_duplicate)
        with self.assertRaises(ResumeStoreError):
            self.store.commit_point(
                self.sid,
                _point(self.sid, "amplifier", scan_round=2, frequency=2.0, power_dbm=0.0),
                markers=CompletionMarkers(
                    stage_task_id=self.sid, scan_round=2, completed_frequencies=(1.0, 2.0)
                ),
                scan_round=_round(self.sid, scan_round=2, ended=True),
            )

    def test_persisted_guard_rejects_tampered_body_or_missing_completed_marker(self):
        self._commit_freq_round(1, 1.0)
        self._commit_freq_round(2, 2.0)

        def attempt_publish():
            return self.store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=self.sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=_full_facts(),
                )
            )

        with _connect(self.database) as connection:
            connection.execute(
                "UPDATE points SET values_json = ? WHERE stage_task_id = ? AND power_dbm = 10.0 AND scan_round = 1",
                ('{"target_input_power_dbm": 10.0, "gain_db": 99.0, "output_power_dut_dbm": 30.0}', self.sid),
            )
        self.assertFalse(attempt_publish().allowed)

        # 恢复正文，改为删除持久完成标记（调用方 facts 仍声明全部完成）
        with _connect(self.database) as connection:
            connection.execute(
                "UPDATE points SET values_json = ? WHERE stage_task_id = ? AND power_dbm = 10.0 AND scan_round = 1",
                ('{"target_input_power_dbm": 10.0, "input_power_dut_dbm": 10.0, "output_power_dut_dbm": 30.0, "gain_db": 20.0}', self.sid),
            )
            connection.execute(
                "UPDATE completion_markers SET completed_frequencies_json = '[]' WHERE stage_task_id = ?",
                (self.sid,),
            )
        self.assertFalse(attempt_publish().allowed)
        self.assertIs(
            self.store.read_summary(self.sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )


class S12N4FinalizationAndTombstoneInvariantTests(unittest.TestCase):
    """S4.1 承担 S1.2-N4 最终核验：定版常量、非定版写前零改动拒绝与墓碑不变量。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    @staticmethod
    def _files_snapshot(db: Path) -> dict[str, tuple[bytes | None, str | None]]:
        out: dict[str, tuple[bytes | None, str | None]] = {}
        for suffix in ("", "-wal", "-shm"):
            target = db.with_name(db.name + suffix)
            if target.exists():
                data = target.read_bytes()
                out[target.name] = (data, hashlib.sha256(data).hexdigest())
            else:
                out[target.name] = (None, None)
        return out

    def test_finalized_schema_version_constant_is_three_and_new_store_works(self):
        self.assertEqual(resume_schema.RESUME_SCHEMA_VERSION, "3")
        db = self.root / "fresh" / "resume.sqlite3"
        db.parent.mkdir(parents=True)
        store = SqliteResumeStore(db, create_schema=True, journal_mode="WAL")
        sid = _create(store, "cable_loss")
        with closing(sqlite3.connect(str(db))) as raw:
            self.assertEqual(resume_schema.detect_schema_version(raw), "3")
        _commit(store, sid, "cable_loss", frequency=1.0)
        store.update_display_name(sid, "线损任务A")
        self.assertEqual(store.read_summary(sid).display_name, "线损任务A")
        self.assertEqual(store.read_progress(sid).committed_valid_points, 1)

        # 重开后写入与幂等正常；同容器第二阶段任务独立写入
        reopened = SqliteResumeStore(db, create_schema=False, journal_mode="WAL")
        _commit(reopened, sid, "cable_loss", frequency=1.0)
        driver_sid = _create(reopened, "driver_mapping")
        self.assertEqual(reopened.read_summary(driver_sid).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(reopened.read_summary(sid).display_name, "线损任务A")
        with self.assertRaises(ResumeStoreError):
            _create(reopened, "cable_loss")

    def _write_entry_points(self, store: SqliteResumeStore, sid: str, run_id: str, snap_task=None):
        stage = "cable_loss"
        point = _point(sid, stage, scan_round=1, frequency=2.0, path="path2")
        markers = CompletionMarkers(
            stage_task_id=sid, scan_round=1, completed_path_frequencies=(("path2", 2.0),)
        )
        scan_round = ScanRound(
            stage_task_id=sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at=ROUND_STARTED
        )
        active_attempt = AttemptRecord(
            stage_task_id=sid, attempt_id=9, started_at=ROUND_STARTED,
            ended_at=None, outcome=AttemptOutcome.ACTIVE,
        )
        interruption = InterruptionRecord(
            stage_task_id=sid, attempt_id=9, started_at=ROUND_STARTED,
            interrupted_at=ROUND_ENDED, time_known=True, reason_known=True,
            kind=InterruptionKind.MANUAL_STOP, abnormal=False,
        )
        start_pos = ResumeStartPosition(
            stage_task_id=sid, stage=stage, scan_round=1, path="path2",
            frequency_ghz=2.0, power_dbm=None, target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        recovery = RecoveryRecord(
            stage_task_id=sid, attempt_id=9, resumed_at=ROUND_ENDED,
            start_position=start_pos, explicit_continue=True, safety_check_id="chk-s12n4",
        )
        protection = ProtectionRecord(
            stage_task_id=sid, triggered=True, active=True, trigger_reason="s12n4",
            triggered_round=1, triggered_point=point.point,
        )
        transition = DeliveryTransitionRequest(
            stage_task_id=sid,
            expected_current=TaskDeliveryStatus.MEASURING,
            target=TaskDeliveryStatus.MEASURING,
            facts=DeliveryFacts(),
        )
        new_sid = build_stage_task_id(run_id, stage)
        create_req = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=_grid(new_sid, stage, frequencies=(1.0,), paths=("path1",)),
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=new_sid, kind=FrozenDocumentKind.CONFIG,
                    schema_version="stage-config/1.0",
                    body=json.dumps({"run_config": RUN_CONFIG, "hardware_config": HARDWARE_CONFIG}).encode("utf-8"),
                ),
            ),
        )
        if snap_task is None:
            snap_task = store.read_formal_publish_snapshot(sid)["task"]
        unresolved_intent = {
            "stage_task_id": sid, "run_id": run_id, "measurement_type": snap_task["measurement_type"],
            "stage": stage, "created_at": snap_task["created_at"], "schema_version": snap_task["formal_result_schema_version"],
            "formal_status": snap_task["formal_result_status"], "operation_id": "s12n4-op", "status": "unresolved",
            "updated_at": CREATED_AT, "measurement_id": None, "result_path": None, "staging_path": None,
            "planned_sha256": None, "size_bytes": None, "source_rounds": None,
            "source_rounds_digest": None, "points_digest": None, "reason": "missing_source_round",
        }
        return (
            ("create_task", lambda: store.create_task(create_req)),
            ("commit_point", lambda: store.commit_point(sid, point, markers=markers, scan_round=scan_round)),
            ("transition_delivery_status", lambda: store.transition_delivery_status(transition)),
            ("save_scan_round", lambda: store.save_scan_round(sid, scan_round)),
            ("save_attempt", lambda: store.save_attempt(sid, active_attempt)),
            ("save_interruption", lambda: store.save_interruption(sid, interruption)),
            ("save_recovery", lambda: store.save_recovery(sid, recovery)),
            ("save_protection", lambda: store.save_protection(sid, protection)),
            ("update_display_name", lambda: store.update_display_name(sid, "新版本拒绝名")),
            ("retire_unfinished_task", lambda: store.retire_unfinished_task(sid)),
            ("close_stale_active_attempts", lambda: store.close_stale_active_attempts(run_id, stage_task_id=sid)),
            ("create_publish_intent", lambda: store.create_publish_intent(unresolved_intent)),
            ("mark_publish_intent", lambda: store.mark_publish_intent(sid, "s12n4-op", status="pending")),
            ("record_unresolved_publish_intent", lambda: store.record_unresolved_publish_intent(sid, reason="v_drift", operation_id="s12n4-op")),
        )

    def test_non_finalized_versions_reject_every_write_with_zero_file_change(self):
        cases = (("v1", "1"), ("v2", "2"), ("v999", "999"), ("missing-key", "<missing-key>"))
        for label, case in cases:
            with self.subTest(version_case=case):
                case_dir = self.root / f"ver-{label}"
                case_dir.mkdir(parents=True)
                db = case_dir / "resume.sqlite3"
                store = SqliteResumeStore(db, create_schema=True, journal_mode="WAL", synchronous="FULL")
                run_id = f"20261223T0102{len(label):02d}Z_v{len(label)}abc"
                run_id = run_id[:20] + "abcd"
                sid = _create(store, "cable_loss", run_id=run_id)
                # 在版本合法时预先打开的写 store 实例（方法内每次事务重查版本，防漂移）
                preopened_writer = SqliteResumeStore(db, create_schema=False, journal_mode="WAL")
                snap_task = store.read_formal_publish_snapshot(sid)["task"]

                raw = sqlite3.connect(str(db), isolation_level=None)
                try:
                    raw.execute("PRAGMA journal_mode=WAL")
                    raw.execute("PRAGMA wal_autocheckpoint=0")
                    raw.execute("BEGIN")
                    if case == "<missing-key>":
                        raw.execute("DELETE FROM resume_meta WHERE key='schema_version'")
                    else:
                        raw.execute(
                            "UPDATE resume_meta SET value=? WHERE key='schema_version'", (case,)
                        )
                    raw.commit()
                    # 保持活跃的读事务持有共享读锁：模拟真实持库会话，避免每次开关连接触发 WAL 索引重建
                    raw.execute("BEGIN")
                    raw.execute("SELECT count(*) FROM resume_meta").fetchone()
                    self.assertTrue(db.with_name(db.name + "-wal").exists())
                    before = self._files_snapshot(db)
                    self.assertIsNotNone(before[db.name + "-wal"][0])

                    for op_name, action in self._write_entry_points(preopened_writer, sid, run_id, snap_task):
                        with self.subTest(op=op_name):
                            with self.assertRaises((resume_schema.ResumeSchemaError, ResumeStoreError)) as caught:
                                action()
                            err = caught.exception
                            if isinstance(err, ResumeStoreError) and not isinstance(err, resume_schema.ResumeSchemaError):
                                self.assertIn(
                                    getattr(err, "reason_code", ""),
                                    ("schema_version_unsupported", "schema_version_missing", "version_unsupported", "store_write_error"),
                                )
                    self.assertEqual(self._files_snapshot(db), before)

                    # 写打开构造器本身也拒绝，且不执行 DDL/改版本
                    with self.assertRaises(resume_schema.ResumeSchemaError):
                        SqliteResumeStore(db, create_schema=True, journal_mode="WAL")
                    with self.assertRaises(resume_schema.ResumeSchemaError):
                        SqliteResumeStore(db, create_schema=False, journal_mode="WAL")
                    self.assertEqual(self._files_snapshot(db), before)

                    if case in ("1", "2"):
                        # 只读浏览对兼容旧版本 1/2 可读且不改任何文件字节
                        ro_store = SqliteResumeStore(db, read_only=True, create_schema=False)
                        self.assertEqual(len(ro_store.list_tasks()), 1)
                        self.assertEqual(ro_store.read_summary(sid).stage_task_id, sid)
                        self.assertEqual(self._files_snapshot(db), before)
                    else:
                        with self.assertRaises((resume_schema.ResumeSchemaError, ResumeStoreError)):
                            SqliteResumeStore(db, read_only=True, create_schema=False).list_tasks()
                        self.assertEqual(self._files_snapshot(db), before)
                finally:
                    raw.close()

                # 恢复正常版本后原库仍可正常打开写入（证明未破坏基础结构）
                raw2 = sqlite3.connect(str(db), isolation_level=None)
                try:
                    raw2.execute(
                        "INSERT OR REPLACE INTO resume_meta (key, value) VALUES ('schema_version', ?)",
                        (resume_schema.RESUME_SCHEMA_VERSION,),
                    )
                finally:
                    raw2.close()
                recovered = SqliteResumeStore(db, create_schema=False, journal_mode="WAL")
                self.assertEqual(recovered.read_summary(sid).stage_task_id, sid)

    def test_tombstone_structure_and_reuse_protection_unchanged(self):
        self.assertEqual(len(TASK_SCOPED_TABLES), 12)
        self.assertNotIn("retired_stage_task_ids", TASK_SCOPED_TABLES)
        self.assertIn("publish_intents", TASK_SCOPED_TABLES)
        db = self.root / "tomb" / "resume.sqlite3"
        db.parent.mkdir(parents=True)
        store = SqliteResumeStore(db, create_schema=True, journal_mode="WAL")
        cable = _create(store, "cable_loss")
        driver = _create(store, "driver_mapping")

        with closing(sqlite3.connect(str(db))) as raw:
            raw.row_factory = sqlite3.Row
            info = raw.execute("PRAGMA table_info(retired_stage_task_ids)").fetchall()
            self.assertEqual(len(info), 8)
            self.assertEqual(info[0]["name"], "stage_task_id")
            self.assertEqual([r["name"] for r in info if r["pk"]], ["stage_task_id"])
            fks = raw.execute("PRAGMA foreign_key_list(retired_stage_task_ids)").fetchall()
            self.assertEqual(fks, [])
            ddl = raw.execute(
                "SELECT sql FROM sqlite_master WHERE name='retired_stage_task_ids'"
            ).fetchone()[0]
            self.assertIn("UNIQUE (run_id, stage)", ddl)

        retired_id = store.retire_unfinished_task(cable)
        self.assertTrue(retired_id)
        with closing(sqlite3.connect(str(db))) as raw:
            raw.row_factory = sqlite3.Row
            tomb = dict(raw.execute(
                "SELECT * FROM retired_stage_task_ids WHERE stage_task_id=?", (cable,)
            ).fetchone())
            self.assertEqual(tomb["delete_operation_id"], retired_id)
            self.assertEqual(len(tomb), 8)
            self.assertEqual(tomb["run_id"], RUN_ID)
            self.assertEqual(tomb["stage"], "cable_loss")
            for table in TASK_SCOPED_TABLES:
                count = raw.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE stage_task_id=?", (cable,)
                ).fetchone()[0]
                self.assertEqual(count, 0, table)

        # 墓碑防复用：同 stage_task_id（即便 created_at 不同）仍不可 create_task
        with self.assertRaises(ResumeStoreError) as caught:
            _create(store, "cable_loss")
        self.assertEqual(caught.exception.reason_code, "stage_task_id_retired")

        # S4.1 意图写方法对墓碑身份拒绝且不复活行、不改墓碑
        for action in (
            lambda: store.record_unresolved_publish_intent(cable, reason="x"),
            lambda: store.mark_publish_intent(cable, "op-x", status="unresolved", reason="x"),
        ):
            with self.assertRaises(ResumeStoreError) as intent_err:
                action()
            self.assertIn(intent_err.exception.reason_code, ("stage_task_retired", "stage_task_id_retired", "publish_intent_not_found"))

        with closing(sqlite3.connect(str(db))) as raw:
            raw.row_factory = sqlite3.Row
            after_tomb = dict(raw.execute(
                "SELECT * FROM retired_stage_task_ids WHERE stage_task_id=?", (cable,)
            ).fetchone())
            self.assertEqual(after_tomb, tomb)
            self.assertIsNone(raw.execute(
                "SELECT 1 FROM stage_tasks WHERE stage_task_id=?", (cable,)
            ).fetchone())
            # 兄弟阶段行保持存在且未改交付状态
            self.assertEqual(
                raw.execute("SELECT delivery_status FROM stage_tasks WHERE stage_task_id=?", (driver,)).fetchone()[0],
                "MEASURING",
            )


class PublishIntentStoreBehaviorTests(unittest.TestCase):
    """S4.1 SqliteResumeStore 意图持久化方法契约：预计算/公式/墓碑/状态边界。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "c" / "resume.sqlite3"
        self.db.parent.mkdir(parents=True)
        self.store = SqliteResumeStore(self.db, create_schema=True, journal_mode="WAL")
        self.sid = self._make_pending_publish()

    def _make_pending_publish(self) -> str:
        grid = PlannedMeasurementGrid(
            stage_task_id=self.sid_placeholder("20261223T020203Z_pp0001", "cable_loss"),
            stage="cable_loss", frequencies=(1.0,), paths=("path1", "path2"),
        )
        sid = grid.stage_task_id
        self.store.create_task(CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(sid.split(":")[0], "cable_loss"),
            grid=grid, created_at=CREATED_AT,
            frozen_documents=(_config_document(sid),),
        ))
        pts = [
            _point(sid, "cable_loss", scan_round=1, frequency=1.0, path="path1"),
            _point(sid, "cable_loss", scan_round=1, frequency=1.0, path="path2"),
        ]
        for idx, pt in enumerate(pts):
            pairs = (("path1", 1.0),) if idx == 0 else (("path1", 1.0), ("path2", 1.0))
            self.store.commit_point(
                sid, pt,
                markers=CompletionMarkers(stage_task_id=sid, scan_round=1, completed_path_frequencies=pairs),
                scan_round=_round(sid, scan_round=1, ended=(idx == len(pts) - 1)),
            )
        dec = self.store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid,
            expected_current=TaskDeliveryStatus.MEASURING,
            target=TaskDeliveryStatus.PENDING_PUBLISH,
            facts=DeliveryFacts(
                valid_points_complete=True, grid_complete=True,
                complete_valid_round_exists=True, protection_cleared=True,
            ),
        ))
        self.assertTrue(dec.allowed, dec.reason_code)
        return sid

    @staticmethod
    def sid_placeholder(run_id: str, stage: str) -> str:
        return build_stage_task_id(run_id, stage)

    def _intent_row(self, operation_id="op-1", status="pending", reason=None, with_plan=True):
        from application.resume.formal_result_builder import canonical_json_bytes, compute_measurement_id, sha256_hex

        task = self.store.read_formal_publish_snapshot(self.sid)["task"]
        source_rounds = {"path1": {"1.0": 1}, "path2": {"1.0": 1}}
        source_text = canonical_json_bytes(source_rounds).decode("utf-8")
        rounds_digest = sha256_hex(source_text.encode("utf-8"))
        points_digest = "d" * 64
        measurement_id = compute_measurement_id(self.sid, "cable_loss", rounds_digest, points_digest)
        has_plan = status != "unresolved" and with_plan or (status == "unresolved" and with_plan and reason is not None and reason != "all_null")
        if reason is None and status == "unresolved":
            reason = "missing_source_round"
        return {
            "stage_task_id": self.sid,
            "run_id": task["run_id"],
            "measurement_type": task["measurement_type"],
            "stage": "cable_loss",
            "created_at": task["created_at"],
            "schema_version": task["formal_result_schema_version"],
            "formal_status": task["formal_result_status"],
            "operation_id": operation_id,
            "status": status,
            "updated_at": CREATED_AT,
            "measurement_id": measurement_id if has_plan else None,
            "result_path": f"test_results/cable_loss/{measurement_id}.json" if has_plan else None,
            "staging_path": f"test_results/cable_loss/.resume_staging/{measurement_id}.{operation_id}.tmp.json" if has_plan else None,
            "planned_sha256": "e" * 64 if has_plan else None,
            "size_bytes": 128 if has_plan else None,
            "source_rounds": source_text if has_plan else None,
            "source_rounds_digest": rounds_digest if has_plan else None,
            "points_digest": points_digest if has_plan else None,
            "reason": reason if status == "unresolved" else None,
        }

    def test_create_pending_idempotent_and_registered_marking_without_delivery_change(self):
        row = self._intent_row("op-p1", status="pending")
        created = self.store.create_publish_intent(row)
        self.assertEqual(created["status"], "pending")
        # 幂等重入同 operation_id 同内容不报错
        again = self.store.create_publish_intent(dict(row, updated_at="2026-12-23T01:02:06Z"))
        self.assertEqual(again["operation_id"], "op-p1")
        self.assertEqual(created["created_at"], again["created_at"])
        # 同 operation_id 内容不一致拒绝
        with self.assertRaises(ResumeStoreError):
            self.store.create_publish_intent(dict(row, size_bytes=999))

        marked = self.store.mark_publish_intent(self.sid, "op-p1", status="registered")
        self.assertEqual(marked["status"], "registered")
        self.assertEqual(
            self.store.read_summary(self.sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        self.assertEqual(self.store.read_publish_intents(self.sid)[0]["status"], "registered")

    def test_unresolved_all_null_and_precomputed_preserved_across_restart(self):
        row = self._intent_row("op-p2", status="pending")
        self.store.create_publish_intent(row)
        # 转为 unresolved：八列保留原预计算值不改写
        unresolved = self.store.record_unresolved_publish_intent(
            self.sid, reason="publish_digest_conflict", operation_id="op-p2"
        )
        self.assertEqual(unresolved["status"], "unresolved")
        self.assertEqual(unresolved["reason"], "publish_digest_conflict")
        for column in self._intent_row().keys():
            if column not in ("status", "reason", "updated_at"):
                self.assertEqual(unresolved[column], row[column])

        # 新插入全 NULL unresolved
        all_null = self.store.record_unresolved_publish_intent(
            self.sid, reason="missing_source_round", operation_id="op-u-null"
        )
        for col in ("measurement_id", "result_path", "staging_path", "planned_sha256", "size_bytes", "source_rounds", "source_rounds_digest", "points_digest"):
            self.assertIsNone(all_null[col])

        reopened = SqliteResumeStore(self.db, create_schema=False, journal_mode="WAL")
        rows = reopened.read_publish_intents(self.sid)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "unresolved" and r["reason"] for r in rows))

        # 墓碑/已删身份拒写 unresolved 且不复活行
        other_db = self.root / "d" / "resume.sqlite3"
        other_db.parent.mkdir(parents=True)
        other = SqliteResumeStore(other_db, create_schema=True)
        osid = _create(other, "driver_mapping")
        other.retire_unfinished_task(osid)
        with self.assertRaises(ResumeStoreError) as caught:
            other.record_unresolved_publish_intent(osid, reason="stage_task_retired")
        self.assertEqual(caught.exception.reason_code, "stage_task_retired")
        with self.assertRaises(ResumeStoreError):
            other.record_unresolved_publish_intent(build_stage_task_id("20261223T020203Z_absent1", "cable_loss"), reason="x")
        self.assertEqual(other.read_publish_intents(osid), ())

    def test_mark_publish_intent_conflict_unresolved_preserves_eight_columns(self):
        # 库内已有 pending 行且公式字段被外部篡改（measurement_id 不符）：常规 record_unresolved 传
        # precomputed_intent 会拒绝；专用原语必须只改 status/reason 并保留八列原值。
        row = self._intent_row("op-conflict-1", status="pending")
        self.store.create_publish_intent(row)
        with closing(sqlite3.connect(str(self.db), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE publish_intents SET measurement_id='cable_loss_' || ? WHERE stage_task_id=?",
                ("0" * 32, self.sid),
            )
        before = self.store.read_publish_intents(self.sid)[0]

        marked = self.store.mark_publish_intent_conflict_unresolved(
            self.sid, reason="fixed_metadata_conflict", operation_id="non-existent-caller-op"
        )
        self.assertIsNotNone(marked)
        self.assertEqual(marked["status"], "unresolved")
        self.assertEqual(marked["reason"], "fixed_metadata_conflict")
        for col in row.keys():
            if col not in ("status", "reason", "updated_at"):
                self.assertEqual(marked[col], before[col], col)

        # 幂等：已 unresolved 不覆盖首个非空 reason；空 reason 拒绝
        again = self.store.mark_publish_intent_conflict_unresolved(
            self.sid, reason="another_reason", operation_id="op-conflict-1"
        )
        self.assertEqual(again["reason"], "fixed_metadata_conflict")
        with self.assertRaises(ResumeStoreError):
            self.store.mark_publish_intent_conflict_unresolved(self.sid, reason="   ")

        # 无 intent 行时绝不 INSERT（在下方无 intent 任务断言）；重启后仅 1 行保持 unresolved
        reopened = SqliteResumeStore(self.db, create_schema=False, journal_mode="WAL")
        self.assertEqual(len(reopened.read_publish_intents(self.sid)), 1)
        self.assertEqual(reopened.read_publish_intents(self.sid)[0]["status"], "unresolved")

        other_db = self.root / "empty-intent" / "resume.sqlite3"
        other_db.parent.mkdir(parents=True, exist_ok=True)
        other = SqliteResumeStore(other_db, create_schema=True)
        osid = _create(other, "driver_mapping")
        self.assertIsNone(
            other.mark_publish_intent_conflict_unresolved(osid, reason="no_db_row")
        )
        self.assertEqual(other.read_publish_intents(osid), ())
        other.retire_unfinished_task(osid)
        with self.assertRaises(ResumeStoreError) as caught:
            other.mark_publish_intent_conflict_unresolved(osid, reason="stage_task_retired")
        self.assertEqual(caught.exception.reason_code, "stage_task_retired")
        self.assertEqual(other.read_publish_intents(osid), ())


if __name__ == "__main__":
    unittest.main()
