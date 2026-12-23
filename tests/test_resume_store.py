"""S1.2 续测 SQLite 存档适配器行为测试（逐点事务、冻结正文、阶段隔离）。"""

from contextlib import contextmanager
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
    TaskDeliveryStatus,
    build_stage_task_id,
)
from infrastructure.persistence.resume_files import (
    backup_resume_database,
    build_stage_config_document_body,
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


def _create(store, stage, *, calibration=False, grid=None):
    stage_task_id = build_stage_task_id(RUN_ID, stage)
    documents = [_config_document(stage_task_id)]
    if calibration:
        documents.append(_calibration_document(stage_task_id))
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(RUN_ID, stage),
            grid=grid if grid is not None else _grid(stage_task_id, stage),
            created_at=CREATED_AT,
            frozen_documents=tuple(documents),
        )
    )
    return stage_task_id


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
    return CommittedPoint(
        point=identity,
        values={"raw": 0.25} if values is None else values,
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
    return CommittedPoint(
        point=identity,
        values={"raw_dbm": -20.0} if values is None else values,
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


def _commit(store, stage_task_id, stage, *, scan_round=1, frequency=1.0, point=None):
    return store.commit_point(
        stage_task_id,
        point if point is not None else _point(stage_task_id, stage, scan_round=scan_round, frequency=frequency),
        markers=_markers(stage_task_id, stage, scan_round=scan_round, frequency=frequency),
        scan_round=_round(stage_task_id, scan_round=scan_round),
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
    result = None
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
            scan_round=round_value,
        )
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
        first = _commit(self.store, stage_task_id, "driver_mapping", frequency=1.0)
        snapshot = _stage_snapshot(self.database, stage_task_id)
        with patch.object(
            self.store, "_write_progress", side_effect=RuntimeError("模拟进度写失败")
        ):
            with self.assertRaises(RuntimeError):
                _commit(self.store, stage_task_id, "driver_mapping", frequency=2.0)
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
        round_value = _round(stage_task_id)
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
        round_value = _round(stage_task_id)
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
                {"raw_points": [{"target_input_dbm": -10.0, "output_dbm": -3.5}],
                 "target_mapping": [{"frequency_ghz": 1.0, "target_input_dbm": -10.0}]},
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
        round_value = _round(stage_task_id)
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

    def test_amplifier_five_of_six_with_all_frequencies_closed_publishes(self):
        stage_task_id = build_stage_task_id(RUN_ID, "amplifier")
        grid = _grid(
            stage_task_id,
            "amplifier",
            frequencies=(1.0, 2.0),
            powers=(0.0, 10.0, 20.0),
        )
        _create(self.store, "amplifier", grid=grid)
        markers = _full_markers(grid)
        round_value = _round(stage_task_id)
        for frequency, power in (
            (1.0, 0.0),
            (1.0, 10.0),
            (1.0, 20.0),
            (2.0, 0.0),
            (2.0, 10.0),
        ):
            result = self.store.commit_point(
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
            self.assertTrue(result.accepted)
        progress = self.store.read_progress(stage_task_id)
        self.assertEqual(progress.planned_points_total, 6)
        self.assertEqual(progress.committed_valid_points, 5)
        self.assertEqual(progress.valid_frequencies, (1.0, 2.0))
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

    def test_amplifier_publish_rejects_missing_frequency_unclosed_protection_and_unfinished_round(
        self,
    ):
        scenarios = (
            "missing_frequency",
            "unclosed",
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
                round_value = _round(stage_task_id)
                if scenario == "missing_frequency":
                    coordinates = (
                        (1.0, 0.0),
                        (1.0, 10.0),
                        (1.0, 20.0),
                    )
                else:
                    coordinates = (
                        (1.0, 0.0),
                        (1.0, 10.0),
                        (1.0, 20.0),
                        (2.0, 0.0),
                        (2.0, 10.0),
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
            round_value = _round(raw_stage)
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
            with self.assertRaises(sqlite3.OperationalError):
                with other._transaction():
                    pass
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
        self.assertEqual(rows[0]["handling_step"], DELIVERY_CONFLICT_HANDLING_STEP)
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
        self.store.delete_task(cable)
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
            read_only.delete_task(stage_task_id)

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


if __name__ == "__main__":
    unittest.main()
