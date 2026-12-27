"""S1.2 阶段任务分区 SQLite schema 对照测试（约束、唯一键与阶段隔离）。"""

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from domain.resume.models import TASK_SCOPED_TABLES
from infrastructure.persistence import resume_schema


RUN_ID = "20261223T010203Z_abcd1234"
SECOND_RUN_ID = "20261223T020304Z_beef5678"
CREATED_AT = "2026-12-23T01:02:03Z"
STAGE_MAP = {
    "cable_loss": ("cable_loss", "1.0"),
    "driver_mapping": ("driver_power_mapping", "2.0"),
    "amplifier": ("amplifier", "1.0"),
}


def _open(path):
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    resume_schema.create_resume_schema(connection)
    connection.commit()
    return connection


def _stage_values(stage_name, run_id=RUN_ID, **overrides):
    measurement_type, schema_version = STAGE_MAP[stage_name]
    if stage_name == "cable_loss":
        frequencies, paths, targets, powers, total = "[1.0,2.0]", '["path1","path2"]', "[]", "[]", 4
    elif stage_name == "driver_mapping":
        frequencies, paths, targets, powers, total = "[1.0,2.0]", "[]", "[-10.0]", "[]", 2
    else:
        frequencies, paths, targets, powers, total = "[1.0,2.0]", "[]", "[]", "[0.0]", 2
    values = {
        "stage_task_id": f"{run_id}:{stage_name}",
        "run_id": run_id,
        "stage": stage_name,
        "created_at": CREATED_AT,
        "measurement_type": measurement_type,
        "formal_result_schema_version": schema_version,
        "formal_result_status": "completed",
        "delivery_status": "MEASURING",
        "delivery_reason": None,
        "display_name": None,
        "planned_frequencies_json": frequencies,
        "planned_paths_json": paths,
        "planned_target_inputs_json": targets,
        "planned_power_points_json": powers,
        "planned_points_total": total,
    }
    values.update(overrides)
    return values


def _insert_stage(connection, stage, run_id=RUN_ID, **overrides):
    values = _stage_values(stage, run_id=run_id, **overrides)
    _insert_values(connection, values)
    return values


def _insert_values(connection, values):
    connection.execute(
        """
        INSERT INTO stage_tasks (
            stage_task_id, run_id, stage, created_at, measurement_type,
            formal_result_schema_version, formal_result_status,
            delivery_status, delivery_reason, display_name,
            planned_frequencies_json, planned_paths_json,
            planned_target_inputs_json, planned_power_points_json,
            planned_points_total
        ) VALUES (
            :stage_task_id, :run_id, :stage, :created_at, :measurement_type,
            :formal_result_schema_version, :formal_result_status,
            :delivery_status, :delivery_reason, :display_name,
            :planned_frequencies_json, :planned_paths_json,
            :planned_target_inputs_json, :planned_power_points_json,
            :planned_points_total
        )
        """,
        values,
    )


def _point_values(stage, stage_task_id=None, scan_round=1, frequency=1.0, **overrides):
    path = "path1" if stage == "cable_loss" else None
    target = -10.0 if stage == "driver_mapping" else None
    power = 0.0 if stage == "amplifier" else None
    measurement_type = STAGE_MAP[stage][0]
    values = {
        "stage_task_id": stage_task_id or f"{RUN_ID}:{stage}",
        "scan_round": scan_round,
        "measurement_type": measurement_type,
        "point_kind": "target",
        "frequency_ghz": frequency,
        "path": path,
        "target_input_dbm": target,
        "power_dbm": power,
        "source_power_dbm": None,
        "path_key": "" if path is None else path,
        "target_key": "" if target is None else repr(target),
        "power_key": "" if power is None else repr(power),
        "source_key": "",
        "valid": 1,
        "complete": 1,
        "values_json": '{"raw":0.25}',
        "committed_at": CREATED_AT,
    }
    values.update(overrides)
    return values


def _insert_point(connection, stage, **overrides):
    values = _point_values(stage, **overrides)
    connection.execute(
        """
        INSERT INTO points (
            stage_task_id, scan_round, measurement_type, point_kind,
            frequency_ghz, path, target_input_dbm, power_dbm, source_power_dbm,
            path_key, target_key, power_key, source_key, valid, complete,
            values_json, committed_at
        ) VALUES (
            :stage_task_id, :scan_round, :measurement_type, :point_kind,
            :frequency_ghz, :path, :target_input_dbm, :power_dbm,
            :source_power_dbm, :path_key, :target_key, :power_key, :source_key,
            :valid, :complete, :values_json, :committed_at
        )
        """,
        values,
    )
    return values


def _insert_round(connection, stage, **overrides):
    values = {
        "stage_task_id": f"{RUN_ID}:{stage}",
        "scan_round": 1,
        "status": "completed",
        "started_at": "2026-12-23T01:02:04Z",
        "ended_at": "2026-12-23T01:02:05Z",
        "protection_triggered": 0,
    }
    values.update(overrides)
    connection.execute(
        """
        INSERT INTO scan_rounds (
            stage_task_id, scan_round, status, started_at, ended_at,
            protection_triggered
        ) VALUES (
            :stage_task_id, :scan_round, :status, :started_at, :ended_at,
            :protection_triggered
        )
        """,
        values,
    )
    return values


def _insert_progress(connection, stage, **overrides):
    values = {
        "stage_task_id": f"{RUN_ID}:{stage}",
        "scan_round": 1,
        "planned_points_total": 1,
        "committed_valid_points": 1,
        "last_scan_round": None,
        "last_frequency_ghz": None,
        "last_point_kind": None,
        "last_path": None,
        "last_target_input_dbm": None,
        "last_power_dbm": None,
        "last_source_power_dbm": None,
        "last_valid_points": None,
        "updated_at": CREATED_AT,
    }
    values.update(overrides)
    connection.execute(
        """
        INSERT INTO progress_snapshots (
            stage_task_id, scan_round, planned_points_total,
            committed_valid_points, last_scan_round, last_frequency_ghz,
            last_point_kind, last_path, last_target_input_dbm, last_power_dbm,
            last_source_power_dbm, last_valid_points, updated_at
        ) VALUES (
            :stage_task_id, :scan_round, :planned_points_total,
            :committed_valid_points, :last_scan_round, :last_frequency_ghz,
            :last_point_kind, :last_path, :last_target_input_dbm,
            :last_power_dbm, :last_source_power_dbm, :last_valid_points,
            :updated_at
        )
        """,
        values,
    )
    return values


class ResumeSchemaContractTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.path = Path(self._directory.name) / "resume.sqlite3"
        self.connection = _open(self.path)
        self.addCleanup(self._directory.cleanup)
        self.addCleanup(self.connection.close)

    def _commit(self):
        self.connection.commit()

    def test_schema_version_and_all_contract_tables_exist(self):
        self.assertEqual(
            resume_schema.detect_schema_version(self.connection),
            resume_schema.RESUME_SCHEMA_VERSION,
        )
        tables = {
            row[0]
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for name in resume_schema.expected_table_names():
            self.assertIn(name, tables)
        for name in TASK_SCOPED_TABLES:
            self.assertIn(name, tables)
        self.assertEqual(len(TASK_SCOPED_TABLES), 12)

    def test_stage_task_id_is_not_null_and_must_be_canonical(self):
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        invalid_rows = (
            ("empty run", _stage_values("cable_loss", run_id="", stage_task_id=":cable_loss")),
            ("missing separator", _stage_values("cable_loss", stage_task_id=RUN_ID)),
            (
                "extra colon",
                _stage_values(
                    "cable_loss",
                    stage_task_id=f"{RUN_ID}:cable_loss:extra",
                ),
            ),
            (
                "mismatched run",
                _stage_values(
                    "cable_loss",
                    stage_task_id=f"{RUN_ID}:amlifier",
                ),
            ),
            (
                "trailing space",
                _stage_values(
                    "cable_loss",
                    stage_task_id=f"{RUN_ID}:cable_loss ",
                ),
            ),
        )
        for label, values in invalid_rows:
            with self.subTest(case=label):
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_values(self.connection, values)
        null_values = _stage_values("cable_loss")
        null_values["stage_task_id"] = None
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_values(self.connection, null_values)

    def test_stage_measurement_and_schema_mapping_is_fixed(self):
        invalid = (
            _stage_values("cable_loss", measurement_type="amplifier"),
            _stage_values("driver_mapping", formal_result_schema_version="1.0"),
            _stage_values("amplifier", formal_result_schema_version="2.0"),
            _stage_values("cable_loss", stage="not_a_stage"),
        )
        for values in invalid:
            with self.subTest(values=values):
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_values(self.connection, values)

    def test_stage_task_id_and_run_stage_are_unique(self):
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_stage(self.connection, "cable_loss")
        _insert_stage(self.connection, "driver_mapping")
        _insert_stage(self.connection, "cable_loss", run_id=SECOND_RUN_ID)
        self._commit()
        rows = self.connection.execute(
            "SELECT stage FROM stage_tasks ORDER BY stage"
        ).fetchall()
        self.assertEqual([row[0] for row in rows], ["cable_loss", "cable_loss", "driver_mapping"])
        sql = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='stage_tasks'"
        ).fetchone()[0]
        self.assertIn("UNIQUE (run_id, stage)", sql)
        self.assertIn("stage_task_id = run_id || ':' || stage", sql)

    def test_delivery_status_is_not_null_enum_and_has_no_default(self):
        columns = {
            row["name"]: row for row in self.connection.execute("PRAGMA table_info(stage_tasks)")
        }
        self.assertEqual(columns["delivery_status"]["notnull"], 1)
        self.assertIsNone(columns["delivery_status"]["dflt_value"])
        _insert_stage(self.connection, "amplifier")
        self._commit()
        bad_values = (None, "", "measuring", "UNKNOWN")
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        "UPDATE stage_tasks SET delivery_status = ? WHERE stage = 'amplifier'",
                        (value,),
                    )
        self.connection.execute(
            "UPDATE stage_tasks SET delivery_status = 'REPAIRING', "
            "delivery_reason = '修复中' WHERE stage = 'amplifier'"
        )
        self._commit()
        row = self.connection.execute(
            "SELECT delivery_status, delivery_reason FROM stage_tasks WHERE stage='amplifier'"
        ).fetchone()
        self.assertEqual((row["delivery_status"], row["delivery_reason"]), ("REPAIRING", "修复中"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE stage_tasks SET delivery_reason = '' WHERE stage = 'amplifier'"
            )

    def test_planned_grid_columns_are_not_null_and_immutable(self):
        columns = {
            row["name"]: row
            for row in self.connection.execute("PRAGMA table_info(stage_tasks)")
        }
        for name in (
            "planned_frequencies_json",
            "planned_paths_json",
            "planned_target_inputs_json",
            "planned_power_points_json",
            "planned_points_total",
        ):
            with self.subTest(column=name):
                self.assertEqual(columns[name]["notnull"], 1)
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        row = self.connection.execute(
            "SELECT planned_points_total, planned_paths_json "
            "FROM stage_tasks WHERE stage = 'cable_loss'"
        ).fetchone()
        self.assertEqual((row["planned_points_total"], row["planned_paths_json"]), (4, '["path1","path2"]'))
        for statement in (
            "UPDATE stage_tasks SET planned_points_total = 5 WHERE stage = 'cable_loss'",
            "UPDATE stage_tasks SET planned_frequencies_json = '[2.0]' "
            "WHERE stage = 'cable_loss'",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(statement)
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_values(
                self.connection,
                _stage_values("amplifier", planned_points_total=0),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_values(
                self.connection,
                _stage_values("amplifier", planned_power_points_json=""),
            )

    def test_created_at_requires_utc_rfc3339_shape(self):
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        for value in ("2026-12-23 01:02:03", "2026-12-23T01:02:03.000Z", "", "not-a-time"):
            with self.subTest(value=value):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        "UPDATE stage_tasks SET created_at = ? WHERE stage='cable_loss'",
                        (value,),
                    )

    def test_every_task_scoped_table_has_stage_task_id_not_null_and_in_key(self):
        for table in TASK_SCOPED_TABLES:
            with self.subTest(table=table):
                columns = {
                    row["name"]: row
                    for row in self.connection.execute(f"PRAGMA table_info({table})")
                }
                self.assertIn("stage_task_id", columns)
                self.assertEqual(columns["stage_task_id"]["notnull"], 1)
                primary_key_columns = [
                    row["name"]
                    for row in self.connection.execute(f"PRAGMA table_info({table})")
                    if int(row["pk"]) > 0
                ]
                unique_with_stage = any(
                    [
                        row["name"]
                        for row in self.connection.execute(
                            f"PRAGMA index_info({index['name']})"
                        )
                    ][:1] == ["stage_task_id"]
                    for index in self.connection.execute(f"PRAGMA index_list({table})")
                    if int(index["unique"]) == 1
                )
                self.assertTrue(
                    primary_key_columns[:1] == ["stage_task_id"] or unique_with_stage,
                    f"{table} 的主键/唯一约束必须包含 stage_task_id",
                )

    def test_points_enforce_type_coordinates_validity_and_identity(self):
        _insert_stage(self.connection, "cable_loss")
        _insert_stage(self.connection, "driver_mapping")
        _insert_stage(self.connection, "amplifier")
        self._commit()
        _insert_point(self.connection, "cable_loss")
        _insert_point(self.connection, "driver_mapping")
        _insert_point(self.connection, "amplifier")
        self._commit()
        invalid = (
            ("cable with target", "cable_loss", {"target_input_dbm": -3.0}),
            ("driver without target", "driver_mapping", {"target_input_dbm": None}),
            ("amplifier without power", "amplifier", {"power_dbm": None}),
            ("invalid valid flag", "amplifier", {"valid": 2}),
            ("invalid complete flag", "cable_loss", {"complete": -1}),
            ("empty values json", "cable_loss", {"values_json": ""}),
            ("bad committed_at", "cable_loss", {"committed_at": "2026-12-23 01:02:03"}),
        )
        for label, stage, overrides in invalid:
            with self.subTest(case=label):
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_point(self.connection, stage, **overrides)
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_point(self.connection, "cable_loss")
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_point(
                self.connection,
                "cable_loss",
                stage_task_id=f"{SECOND_RUN_ID}:cable_loss",
            )

    def test_driver_raw_point_identity_and_progress_columns(self):
        _insert_stage(self.connection, "driver_mapping")
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        _insert_point(self.connection, "driver_mapping")
        raw = {
            "point_kind": "driver_raw_point",
            "target_input_dbm": None,
            "target_key": "",
            "source_power_dbm": -3.0,
            "source_key": repr(-3.0),
        }
        _insert_point(self.connection, "driver_mapping", **raw)
        self._commit()
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_point(self.connection, "driver_mapping", **raw)
        _insert_point(
            self.connection,
            "driver_mapping",
            **{**raw, "source_power_dbm": -6.0, "source_key": repr(-6.0)},
        )
        self._commit()
        invalid = (
            ("raw on cable", "cable_loss", raw),
            ("raw with target", "driver_mapping", {**raw, "target_input_dbm": -10.0, "target_key": repr(-10.0)}),
            ("raw without source", "driver_mapping", {**raw, "source_power_dbm": None, "source_key": ""}),
            ("target with source", "driver_mapping", {"source_power_dbm": -3.0, "source_key": repr(-3.0)}),
        )
        for label, stage, overrides in invalid:
            with self.subTest(case=label):
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_point(
                        self.connection,
                        stage,
                        scan_round=2,
                        frequency=2.0,
                        **overrides,
                    )
        _insert_progress(
            self.connection,
            "driver_mapping",
            last_scan_round=1,
            last_frequency_ghz=1.0,
            last_point_kind="driver_raw_point",
            last_source_power_dbm=-3.0,
            last_valid_points=1,
        )
        self._commit()
        base_progress = {
            "last_scan_round": 1,
            "last_frequency_ghz": 1.0,
            "last_point_kind": "driver_raw_point",
            "last_source_power_dbm": -3.0,
            "last_valid_points": 1,
        }
        for overrides in (
            {"last_source_power_dbm": None},
            {"last_path": "path1"},
            {"last_point_kind": "target", "last_source_power_dbm": -3.0},
        ):
            with self.subTest(progress=overrides):
                self.connection.execute(
                    "DELETE FROM progress_snapshots WHERE stage_task_id = ?",
                    (f"{RUN_ID}:driver_mapping",),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_progress(
                        self.connection, "driver_mapping", **{**base_progress, **overrides}
                    )

    def test_scan_round_and_progress_constraints(self):
        _insert_stage(self.connection, "amplifier")
        self._commit()
        _insert_round(self.connection, "amplifier")
        _insert_progress(self.connection, "amplifier")
        self._commit()
        invalid_rounds = (
            {"status": "unknown"},
            {"status": "completed", "ended_at": None},
            {"status": "in_progress", "ended_at": "2026-12-23T01:02:05Z"},
            {"status": "protection_aborted", "protection_triggered": 0},
            {"status": "completed", "protection_triggered": 1},
            {"status": "completed", "ended_at": "2026-12-23T01:00:00Z"},
        )
        for overrides in invalid_rounds:
            with self.subTest(overrides=overrides):
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_round(
                        self.connection, "amplifier", scan_round=2, **overrides
                    )
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_progress(
                self.connection,
                "amplifier",
                planned_points_total=1,
                committed_valid_points=2,
            )
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_progress(
                self.connection,
                "amplifier",
                last_valid_points=2,
            )

    def test_frozen_documents_enforce_hash_size_and_kind(self):
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        body = b'{"schema_version":1}'
        values = {
            "stage_task_id": f"{RUN_ID}:cable_loss",
            "kind": "config",
            "schema_version": "stage-config/1.0",
            "sha256": hashlib.sha256(body).hexdigest(),
            "byte_size": len(body),
            "source_path": None,
            "body": body,
            "created_at": CREATED_AT,
        }
        self.connection.execute(
            """
            INSERT INTO frozen_documents (
                stage_task_id, kind, schema_version, sha256, byte_size,
                source_path, body, created_at
            ) VALUES (
                :stage_task_id, :kind, :schema_version, :sha256, :byte_size,
                :source_path, :body, :created_at
            )
            """,
            values,
        )
        self._commit()
        invalid = (
            {"kind": "other"},
            {"sha256": "abc"},
            {"byte_size": len(body) + 1},
            {"schema_version": " "},
            {"source_path": ""},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        """
                        INSERT INTO frozen_documents (
                            stage_task_id, kind, schema_version, sha256, byte_size,
                            source_path, body, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            values["stage_task_id"],
                            overrides.get("kind", "calibration"),
                            overrides.get("schema_version", "1.0"),
                            overrides.get("sha256", values["sha256"]),
                            overrides.get("byte_size", values["byte_size"]),
                            overrides.get("source_path", None),
                            body,
                            CREATED_AT,
                        ),
                    )

    def test_publish_intent_schema_constraints_and_stage_isolation(self):
        _insert_stage(self.connection, "cable_loss")
        _insert_stage(self.connection, "driver_mapping")
        self._commit()
        base = {
            "stage_task_id": f"{RUN_ID}:cable_loss", "run_id": RUN_ID,
            "measurement_type": "cable_loss", "stage": "cable_loss",
            "created_at": CREATED_AT, "schema_version": "1.0",
            "formal_status": "completed", "operation_id": "op-1",
            "status": "pending", "updated_at": CREATED_AT,
            "measurement_id": "cable_loss_" + "a" * 32,
            "result_path": "test_results/cable_loss/id.json",
            "staging_path": "test_results/cable_loss/.resume_staging/id.op-1.tmp.json",
            "planned_sha256": "a" * 64, "size_bytes": 1,
            "source_rounds": "{}", "source_rounds_digest": "b" * 64,
            "points_digest": "c" * 64, "reason": None,
        }
        columns = tuple(base)
        sql = (
            f"INSERT INTO publish_intents ({', '.join(columns)}) VALUES "
            f"({', '.join(':' + name for name in columns)})"
        )
        self.connection.execute(sql, base)
        sibling = dict(base, stage_task_id=f"{RUN_ID}:driver_mapping",
                       measurement_type="driver_power_mapping", stage="driver_mapping",
                       schema_version="2.0", operation_id="op-1",
                       measurement_id="driver_mapping_" + "d" * 32)
        self.connection.execute(sql, sibling)
        self._commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(sql, base)
        unresolved = dict(base, operation_id="op-unresolved", status="unresolved",
                          measurement_id=None, result_path=None, staging_path=None,
                          planned_sha256=None, size_bytes=None, source_rounds=None,
                          source_rounds_digest=None, points_digest=None,
                          reason="missing_source_round")
        self.connection.execute(sql, unresolved)
        partial = dict(unresolved, operation_id="op-partial", measurement_id=base["measurement_id"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(sql, partial)
        self._commit()
        rows = self.connection.execute(
            "SELECT stage_task_id, operation_id, status FROM publish_intents ORDER BY stage_task_id, operation_id"
        ).fetchall()
        self.assertEqual(len(rows), 3)

    def test_publish_intent_nullability_reason_and_partial_unique_indexes(self):
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        base = {
            "stage_task_id": f"{RUN_ID}:cable_loss", "run_id": RUN_ID,
            "measurement_type": "cable_loss", "stage": "cable_loss",
            "created_at": CREATED_AT, "schema_version": "1.0",
            "formal_status": "completed", "operation_id": "op-base",
            "status": "pending", "updated_at": CREATED_AT,
            "measurement_id": "cable_loss_" + "a" * 32,
            "result_path": "test_results/cable_loss/result.json",
            "staging_path": "test_results/cable_loss/.resume_staging/result.op-base.tmp.json",
            "planned_sha256": "a" * 64, "size_bytes": 1,
            "source_rounds": "{}", "source_rounds_digest": "b" * 64,
            "points_digest": "c" * 64, "reason": None,
        }
        columns = tuple(base)
        sql = (
            f"INSERT INTO publish_intents ({', '.join(columns)}) VALUES "
            f"({', '.join(':' + name for name in columns)})"
        )
        for column in (
            "measurement_id", "result_path", "staging_path", "planned_sha256",
            "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
        ):
            with self.subTest(pending_null_column=column):
                invalid = dict(base, operation_id=f"null-{column}", **{column: None})
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(sql, invalid)

        for reason in (None, "", "   "):
            with self.subTest(unresolved_reason=reason):
                invalid = dict(
                    base, operation_id=f"unresolved-{reason!r}", status="unresolved",
                    measurement_id=None, result_path=None, staging_path=None,
                    planned_sha256=None, size_bytes=None, source_rounds=None,
                    source_rounds_digest=None, points_digest=None, reason=reason,
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(sql, invalid)

        self.connection.execute(sql, base)
        for index, column in enumerate(("measurement_id", "result_path", "staging_path")):
            with self.subTest(unique_column=column):
                duplicate = dict(
                    base,
                    operation_id=f"duplicate-{index}",
                )
                if column != "measurement_id":
                    duplicate["measurement_id"] = "cable_loss_" + f"{index + 1:032x}"
                if column != "result_path":
                    duplicate["result_path"] = f"test_results/cable_loss/result-{index}.json"
                if column != "staging_path":
                    duplicate["staging_path"] = (
                        f"test_results/cable_loss/.resume_staging/result.duplicate-{index}.tmp.json"
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(sql, duplicate)
        partial = dict(
            base, operation_id="unresolved-partial", status="unresolved",
            measurement_id=None, reason="missing_source_round",
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(sql, partial)
        self._commit()

    def test_delivery_states_mirror_and_cascade_with_stage_task(self):
        _insert_stage(self.connection, "cable_loss")
        self._commit()
        row = self.connection.execute(
            "SELECT delivery_status, delivery_reason FROM delivery_states WHERE stage_task_id = ?",
            (f"{RUN_ID}:cable_loss",),
        ).fetchone()
        self.assertEqual((row["delivery_status"], row["delivery_reason"]), ("MEASURING", None))
        self.connection.execute(
            "UPDATE stage_tasks SET delivery_status = 'PENDING_PUBLISH' WHERE stage_task_id = ?",
            (f"{RUN_ID}:cable_loss",),
        )
        self._commit()
        row = self.connection.execute(
            "SELECT delivery_status FROM delivery_states WHERE stage_task_id = ?",
            (f"{RUN_ID}:cable_loss",),
        ).fetchone()
        self.assertEqual(row["delivery_status"], "PENDING_PUBLISH")
        _insert_point(self.connection, "cable_loss")
        _insert_round(self.connection, "cable_loss")
        _insert_progress(self.connection, "cable_loss")
        self._commit()
        self.connection.execute(
            "DELETE FROM stage_tasks WHERE stage_task_id = ?",
            (f"{RUN_ID}:cable_loss",),
        )
        self._commit()
        for table in TASK_SCOPED_TABLES:
            with self.subTest(table=table):
                count = self.connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                    (f"{RUN_ID}:cable_loss",),
                ).fetchone()[0]
                self.assertEqual(count, 0, f"{table} 未随阶段任务级联清理")

    def test_schema_rejects_invalid_stage_and_measuring_initial_contract(self):
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_values(
                self.connection, _stage_values("cable_loss", stage="legacy")
            )
        _insert_stage(self.connection, "cable_loss")
        _insert_stage(self.connection, "driver_mapping", run_id=SECOND_RUN_ID)
        self._commit()
        values = self.connection.execute(
            "SELECT delivery_status FROM stage_tasks ORDER BY stage"
        ).fetchall()
        self.assertEqual([row["delivery_status"] for row in values], ["MEASURING", "MEASURING"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE stage_tasks SET formal_result_status = 'pending' WHERE stage_task_id = ?",
                (f"{RUN_ID}:cable_loss",),
            )


class ResumeSchemaV2TombstoneContractTests(unittest.TestCase):
    """S1.4a ①② ``schema "2"`` 与 ``retired_stage_task_ids`` 墓碑表唯一冻结定义。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.path = Path(self._directory.name) / "resume.sqlite3"
        self.connection = _open(self.path)
        self.addCleanup(self._directory.cleanup)
        self.addCleanup(self.connection.close)

    def _tombstone_values(self, stage="cable_loss", run_id=RUN_ID, **overrides):
        values = {
            "stage_task_id": f"{run_id}:{stage}",
            "run_id": run_id,
            "stage": stage,
            "original_created_at": CREATED_AT,
            "retired_at": "2026-12-24T00:00:00Z",
            "delete_operation_id": "a" * 32,
            "reason_code": "unfinished_stage_retired",
            "audit_digest": hashlib.sha256(b"audit").hexdigest(),
        }
        values.update(overrides)
        return values

    def _insert_tombstone(self, **overrides):
        values = self._tombstone_values(**overrides)
        self.connection.execute(
            """
            INSERT INTO retired_stage_task_ids (
                stage_task_id, run_id, stage, original_created_at,
                retired_at, delete_operation_id, reason_code, audit_digest
            ) VALUES (
                :stage_task_id, :run_id, :stage, :original_created_at,
                :retired_at, :delete_operation_id, :reason_code, :audit_digest
            )
            """,
            values,
        )
        return values

    def test_v2_metadata_eight_columns_unique_and_no_foreign_keys(self):
        self.assertEqual(resume_schema.RESUME_SCHEMA_VERSION, "3")
        self.assertEqual(len(TASK_SCOPED_TABLES), 12)
        self.assertNotIn("retired_stage_task_ids", TASK_SCOPED_TABLES)
        self.assertEqual(
            resume_schema.expected_table_names(),
            ("resume_meta", *TASK_SCOPED_TABLES, "retired_stage_task_ids"),
        )
        self.assertEqual(
            resume_schema.detect_schema_version(self.connection), "3"
        )
        rows = self.connection.execute(
            "PRAGMA table_info(retired_stage_task_ids)"
        ).fetchall()
        self.assertEqual(
            [row["name"] for row in rows],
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
        for row in rows:
            self.assertEqual(row["type"], "TEXT")
            self.assertEqual(row["notnull"], 1)
            if row["name"] == "stage_task_id":
                self.assertEqual(row["pk"], 1)
            else:
                self.assertEqual(row["pk"], 0)

        fks = self.connection.execute(
            "PRAGMA foreign_key_list(retired_stage_task_ids)"
        ).fetchall()
        self.assertEqual(len(fks), 0)
        ddl = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
        ).fetchone()[0]
        self.assertNotIn("REFERENCES", ddl.upper())
        self.assertNotIn("FOREIGN KEY", ddl.upper())

        unique_indexes = [
            row
            for row in self.connection.execute(
                "PRAGMA index_list(retired_stage_task_ids)"
            ).fetchall()
            if int(row[2]) == 1
        ]
        unique_cols = [
            tuple(
                info[2]
                for info in self.connection.execute(
                    f"PRAGMA index_info({idx[1]})"
                ).fetchall()
            )
            for idx in unique_indexes
        ]
        self.assertIn(("run_id", "stage"), unique_cols)

    def test_tombstone_survives_stage_row_delete_under_foreign_keys(self):
        _insert_stage(self.connection, "cable_loss")
        _insert_stage(self.connection, "driver_mapping")
        self.connection.commit()
        self.connection.execute("PRAGMA foreign_keys = ON")
        tomb = self._insert_tombstone()
        self.connection.commit()
        self.connection.execute(
            "DELETE FROM stage_tasks WHERE stage_task_id = ?",
            (tomb["stage_task_id"],),
        )
        self.connection.commit()
        self.assertIsNone(
            self.connection.execute(
                "SELECT 1 FROM stage_tasks WHERE stage_task_id = ?",
                (tomb["stage_task_id"],),
            ).fetchone()
        )
        kept = self.connection.execute(
            "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?",
            (tomb["stage_task_id"],),
        ).fetchone()
        self.assertEqual(dict(kept), tomb)
        # 兄弟阶段行不受影响
        self.assertIsNotNone(
            self.connection.execute(
                "SELECT 1 FROM stage_tasks WHERE stage_task_id = ?",
                (f"{RUN_ID}:driver_mapping",),
            ).fetchone()
        )

    def test_tombstone_check_and_unique_constraints(self):
        self.connection.execute("PRAGMA foreign_keys = ON")
        # 合法基线
        self._insert_tombstone()
        self.connection.commit()

        # 主键与 UNIQUE(run_id, stage)（同 run+stage 不能二次写入）
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_tombstone()
        self.connection.rollback()

        invalid_cases = (
            {"run_id": "20261223T030405Z_different1"},  # stage_task_id 与 run_id:stage 不符
            {"stage": "legacy_stage"},
            {"stage_task_id": f"{RUN_ID}:amplifier"},  # 与 stage 字段不一致
            {"original_created_at": "2026-12-23"},
            {"original_created_at": "2026-12-23T01:02:03"},
            {"original_created_at": "2026-12-23T01:02:03+08:00"},
            {"retired_at": "2026-12-24T00:00:00.000Z"},
            {"retired_at": "not-a-time"},
            {"reason_code": ""},
            {"reason_code": "   "},
            {"audit_digest": "a" * 63},
            {"audit_digest": "A" * 64},  # 大写 hex 不允许
            {"audit_digest": "g" * 64},
            {"stage_task_id": None},
            {"original_created_at": None},
            {"reason_code": None},
            {"audit_digest": None},
        )
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                values = self._tombstone_values()
                values["stage"] = "amplifier"
                values["run_id"] = SECOND_RUN_ID
                values["stage_task_id"] = f"{SECOND_RUN_ID}:amplifier"
                values.update(overrides)
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        """
                        INSERT INTO retired_stage_task_ids (
                            stage_task_id, run_id, stage, original_created_at,
                            retired_at, delete_operation_id, reason_code, audit_digest
                        ) VALUES (
                            :stage_task_id, :run_id, :stage, :original_created_at,
                            :retired_at, :delete_operation_id, :reason_code, :audit_digest
                        )
                        """,
                        values,
                    )
                self.connection.rollback()

        # 合法第二行仍可插入（前面失败回滚未留下半行）
        self._insert_tombstone(stage="amplifier", run_id=SECOND_RUN_ID)
        self.connection.commit()
        count = self.connection.execute(
            "SELECT COUNT(*) FROM retired_stage_task_ids"
        ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_create_and_read_gate_version_rules_without_side_effects(self):
        # 当前版本库 create_resume_schema 幂等不改版本、不重复建行
        resume_schema.create_resume_schema(self.connection)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM resume_meta").fetchone()[0],
            1,
        )

        # 构造显式 v1 库（12 基础表 + resume_meta.schema_version='1'，无墓碑表）
        v1_path = Path(self._directory.name) / "v1.sqlite3"
        v1_conn = sqlite3.connect(str(v1_path))
        try:
            for statement in resume_schema.SCHEMA_STATEMENTS:
                sql = str(statement)
                if resume_schema.RETIRED_STAGE_TASKS_TABLE in sql and sql.lstrip().upper().startswith("CREATE TABLE"):
                    continue
                v1_conn.execute(sql)
            v1_conn.execute(
                "INSERT INTO resume_meta (key, value) VALUES ('schema_version', '1')"
            )
            v1_conn.commit()
            # 只读兼容门禁放行 v1；严格写门禁拒绝 v1
            resume_schema.ensure_read_compatible_resume_schema(v1_conn)
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught:
                resume_schema.ensure_resume_schema(v1_conn)
            self.assertEqual(caught.exception.reason_code, "version_unsupported")
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught_create:
                resume_schema.create_resume_schema(v1_conn)
            self.assertEqual(
                caught_create.exception.reason_code, "version_unsupported"
            )
            v1_conn.rollback()
            self.assertEqual(
                resume_schema.detect_schema_version(v1_conn), "1"
            )
            tables = {
                row[0]
                for row in v1_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertNotIn("retired_stage_task_ids", tables)

            # 未知高版本只读门禁拒绝
            v1_conn.execute(
                "UPDATE resume_meta SET value='99' WHERE key='schema_version'"
            )
            v1_conn.commit()
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught_99:
                resume_schema.ensure_read_compatible_resume_schema(v1_conn)
            self.assertEqual(caught_99.exception.reason_code, "version_unsupported")
            v1_conn.rollback()

            # 版本空白只读门禁报 schema_version_missing
            v1_conn.execute(
                "UPDATE resume_meta SET value='   ' WHERE key='schema_version'"
            )
            v1_conn.commit()
            with self.assertRaises(resume_schema.ResumeSchemaError) as caught_blank:
                resume_schema.ensure_read_compatible_resume_schema(v1_conn)
            self.assertEqual(
                caught_blank.exception.reason_code, "schema_version_missing"
            )
            v1_conn.rollback()
        finally:
            v1_conn.close()


class ResumeReadOnlyAndRenameSchemaContractTests(unittest.TestCase):
    """S1.4c 存储契约补充：只读连接 PRAGMA/URI 契约与命名只改目标列、不触发状态镜像。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.db_path = self.root / "resume.sqlite3"
        self.connection = _open(self.db_path)
        self.addCleanup(self.connection.close)

    def test_display_name_update_does_not_touch_delivery_mirror_or_grid_triggers(self):
        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
        )
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        self.connection.close()
        store = SqliteResumeStore(self.db_path, journal_mode="DELETE")
        cable_id = f"{RUN_ID}:cable_loss"
        amp_id = f"{RUN_ID}:amplifier"
        for stage in ("cable_loss", "amplifier"):
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(RUN_ID, stage),
                    grid=PlannedMeasurementGrid(
                        stage_task_id=f"{RUN_ID}:{stage}",
                        stage=stage,
                        frequencies=(1.0, 2.0),
                        paths=("path1",) if stage == "cable_loss" else (),
                        power_points_dbm=(0.0,) if stage == "amplifier" else (),
                    ),
                    created_at=CREATED_AT,
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=f"{RUN_ID}:{stage}",
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version="1.0",
                            body=b'{"cfg":1}',
                        ),
                    ),
                )
            )

        raw = sqlite3.connect(str(self.db_path))
        raw.row_factory = sqlite3.Row
        try:
            def mirror_rows():
                return tuple(
                    tuple(r)
                    for r in raw.execute(
                        "SELECT stage_task_id, delivery_status, delivery_reason, updated_at "
                        "FROM delivery_states ORDER BY stage_task_id"
                    ).fetchall()
                )

            before_mirror = mirror_rows()
            before_amp = tuple(
                tuple(r) for r in raw.execute("SELECT * FROM stage_tasks WHERE stage_task_id = ?", (amp_id,))
            )
            self.assertEqual(len(before_mirror), 2)

            summary = store.update_display_name(cable_id, "契约线损命名")
            self.assertEqual(summary.display_name, "契约线损命名")
            self.assertEqual(mirror_rows(), before_mirror, "命名不得触碰 delivery_states 镜像或 updated_at")
            after_amp = tuple(
                tuple(r) for r in raw.execute("SELECT * FROM stage_tasks WHERE stage_task_id = ?", (amp_id,))
            )
            self.assertEqual(after_amp, before_amp, "命名不得触碰兄弟阶段行")
            self.assertEqual(
                raw.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='retired_stage_task_ids'"
                ).fetchone()[0],
                1,
            )
        finally:
            raw.close()

    def test_read_only_connection_pragma_contract_and_no_ddl_or_version_drift(self):
        import contextlib
        import hashlib as _hashlib

        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from application.ports.resume_store import ResumeStoreError

        _insert_stage(self.connection, "cable_loss")
        _insert_progress(
            self.connection, "cable_loss", planned_points_total=4, committed_valid_points=0
        )
        self.connection.execute(
            "INSERT INTO completion_markers (stage_task_id, scan_round, completed_paths_json, "
            "completed_path_frequencies_json, completed_frequencies_json, completed_target_points_json, updated_at) "
            "VALUES (?, 1, '[]', '[]', '[]', '[]', ?)",
            (f"{RUN_ID}:cable_loss", CREATED_AT),
        )
        body = b'{"cfg":1}'
        self.connection.execute(
            "INSERT INTO frozen_documents (stage_task_id, kind, schema_version, sha256, byte_size, body, created_at) "
            "VALUES (?, 'config', '1.0', ?, ?, ?, ?)",
            (f"{RUN_ID}:cable_loss", _hashlib.sha256(body).hexdigest(), len(body), body, CREATED_AT),
        )
        self.connection.commit()
        before_bytes = self.db_path.read_bytes()

        ro = SqliteResumeStore(
            self.db_path,
            read_only=True,
            create_schema=False,
            journal_mode="WAL",
            synchronous="OFF",
            busy_timeout_ms=1234,
        )
        traced = []
        real_connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(traced.append)
            return conn

        from unittest.mock import patch

        with patch(
            "infrastructure.persistence.sqlite_resume_store.sqlite3.connect",
            side_effect=traced_connect,
        ):
            with contextlib.closing(ro._connect(write=False)) as conn:
                self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 1234)
                # query_only=ON 下任何业务 DML 在 SQLite 原生层也被拒绝。
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute(
                        "UPDATE stage_tasks SET display_name = 'x' WHERE stage_task_id = ?",
                        (f"{RUN_ID}:cable_loss",),
                    )
            self.assertEqual(len(ro.list_tasks()), 1)

        self.assertTrue(traced)
        for sql in traced:
            up = " ".join(sql.upper().split())
            self.assertFalse(up.startswith("PRAGMA JOURNAL_MODE"), sql)
            self.assertFalse(up.startswith("PRAGMA SYNCHRONOUS"), sql)
            self.assertFalse(up.startswith("CREATE"), sql)
            self.assertFalse(up.startswith("DROP"), sql)
            self.assertFalse(up.startswith("ALTER"), sql)
            self.assertFalse(up.startswith("PRAGMA WAL_CHECKPOINT"), sql)
        self.assertEqual(self.db_path.read_bytes(), before_bytes)

        # 非空库完全缺 resume_meta 表：只读拒绝且不补表。
        bare_path = self.root / "bare.sqlite3"
        bare = sqlite3.connect(str(bare_path))
        bare.execute("CREATE TABLE stage_tasks (stage_task_id TEXT PRIMARY KEY)")
        bare.commit()
        bare.close()
        bare_before = bare_path.read_bytes()
        ro_bare = SqliteResumeStore(bare_path, read_only=True, create_schema=False)
        with self.assertRaises(ResumeStoreError) as caught:
            ro_bare.list_tasks()
        self.assertEqual(caught.exception.reason_code, "schema_version_missing")
        self.assertEqual(bare_path.read_bytes(), bare_before)


class RetireSchemaAndPortContractS14dTests(unittest.TestCase):
    """S1.4d ⑥ 契约与 schema 不变量：RunLayout.resume_store_path、墓碑 8 列、publish_intents DDL、端口签名。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def test_run_layout_protocol_declares_resume_store_path_and_real_layout_matches(self):
        import typing

        from application.ports.run_repository import RunLayout, RunRepositoryPort
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.run_directory import RunDirectoryLayout

        member = getattr(RunLayout, "resume_store_path", None)
        self.assertIsInstance(member, property)
        hints = typing.get_type_hints(member.fget)
        self.assertIs(hints["return"], Path)
        self.assertIn("resume_store_path", dir(RunLayout))
        self.assertIn("layout", RunRepositoryPort.__dict__)

        repo = RunRepository(self.root / "runs")
        layout, _manifest = repo.create_run(
            {"demo": True}, run_id="20261224T010000Z_s14dport"
        )
        self.assertIsInstance(layout, RunDirectoryLayout)
        self.assertIsInstance(layout.resume_store_path, Path)
        self.assertEqual(
            layout.resume_store_path,
            Path(layout.run_directory) / "resume.sqlite3",
        )
        self.assertEqual(layout.run_id, "20261224T010000Z_s14dport")

    def test_retire_port_signatures_and_constants_frozen(self):
        import inspect

        from application.ports.resume_management import ResumeManagementPort
        from application.ports.resume_store import (
            ResumeReadOnlyStorePort,
            ResumeStorePort,
        )
        from domain.resume.models import TaskDeliveryStatus

        self.assertEqual(len(TASK_SCOPED_TABLES), 12)
        self.assertNotIn("retired_stage_task_ids", TASK_SCOPED_TABLES)
        self.assertEqual(resume_schema.RESUME_SCHEMA_VERSION, "3")
        self.assertEqual(len(list(TaskDeliveryStatus)), 6)
        self.assertFalse(hasattr(ResumeStorePort, "delete_task"))
        self.assertFalse(hasattr(ResumeReadOnlyStorePort, "delete_task"))
        self.assertIn("retire_unfinished_task", ResumeStorePort.__dict__)

        params = inspect.signature(ResumeStorePort.retire_unfinished_task).parameters
        self.assertEqual(
            list(params), ["self", "stage_task_id", "reason_code"]
        )
        self.assertEqual(
            params["reason_code"].default, "unfinished_stage_retired"
        )
        self.assertEqual(params["reason_code"].kind, inspect.Parameter.KEYWORD_ONLY)

        sig_retire = inspect.signature(
            __import__(
                "infrastructure.persistence.sqlite_resume_store",
                fromlist=["SqliteResumeStore"],
            ).SqliteResumeStore.retire_unfinished_task
        )
        self.assertEqual(
            list(sig_retire.parameters), ["self", "stage_task_id", "reason_code"]
        )
        self.assertEqual(
            sig_retire.parameters["reason_code"].default,
            "unfinished_stage_retired",
        )

        mgmt_params = inspect.signature(ResumeManagementPort.delete_task).parameters
        self.assertEqual(list(mgmt_params), ["self", "request"])

    def test_schema_version_referenced_via_constant_not_hardcoded_literal(self):
        import ast
        import inspect

        from infrastructure.persistence import sqlite_resume_store

        source = inspect.getsource(sqlite_resume_store)
        tree = ast.parse(source)
        version_attr_refs = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and node.attr == "RESUME_SCHEMA_VERSION"
        ]
        self.assertGreaterEqual(len(version_attr_refs), 1)
        # 确认本模块没有 module-level 另写 schema 版本字符串常量。
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "RESUME_SCHEMA_VERSION":
                        self.fail("sqlite_resume_store 不应自行硬编码 RESUME_SCHEMA_VERSION")

    def test_publish_intents_ddl_has_full_metadata_and_registered_status(self):
        from infrastructure.persistence import resume_schema as rs

        self.assertEqual(
            rs._PUBLISH_INTENT_STATUS_CHECK,
            "status IN ('pending', 'unresolved', 'registered')",
        )
        conn = _open(self.root / "publish_ddl.sqlite3")
        self.addCleanup(conn.close)
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='publish_intents'"
        ).fetchone()[0]
        self.assertIn("PRIMARY KEY (stage_task_id, operation_id)", ddl)
        self.assertIn("FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)", ddl)
        self.assertIn("ON DELETE CASCADE", ddl)
        self.assertIn("status IN ('pending', 'unresolved', 'registered')", ddl)
        for column in (
            "run_id", "measurement_type", "stage", "created_at", "schema_version",
            "formal_status", "operation_id", "measurement_id", "result_path",
            "staging_path", "planned_sha256", "size_bytes", "source_rounds",
            "source_rounds_digest", "points_digest", "reason",
        ):
            self.assertIn(column, ddl)
        indexes = {
            row["name"]: row["sql"]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='publish_intents'"
            )
        }
        self.assertEqual(len([name for name in indexes if name.startswith("idx_publish_intents_")]), 3)

    def test_tombstone_written_by_real_primitive_keeps_eight_column_ddl_no_fk_and_digest(self):
        import json

        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
        )
        from domain.resume.models import (
            PlannedMeasurementGrid,
            StageTaskIdentity,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        db_path = self.root / "live_retire.sqlite3"
        store = SqliteResumeStore(
            db_path,
            journal_mode="WAL",
            synchronous="FULL",
            clock=lambda: "2026-12-24T12:00:00Z",
        )
        run_id = "20261224T010000Z_liveprune"
        stage = "cable_loss"
        sid = f"{run_id}:{stage}"
        body = b'{"schema_version":"stage-config/1.0","demo":true}'
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, stage),
                grid=PlannedMeasurementGrid(
                    stage_task_id=sid,
                    stage=stage,
                    frequencies=(1.0, 2.0),
                    paths=("path1", "path2"),
                ),
                created_at=CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=sid,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="stage-config/1.0",
                        body=body,
                    ),
                ),
            )
        )
        pre_conn = sqlite3.connect(str(db_path))
        try:
            counts_before = {
                table: int(
                    pre_conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?", (sid,)
                    ).fetchone()[0]
                )
                for table in TASK_SCOPED_TABLES
            }
        finally:
            pre_conn.close()
        self.assertGreater(counts_before["frozen_documents"], 0)

        op_id = store.retire_unfinished_task(sid, reason_code="stage_task_delete")
        self.assertTrue(op_id)

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = ON")
        info = conn.execute("PRAGMA table_info(retired_stage_task_ids)").fetchall()
        self.assertEqual(
            [r["name"] for r in info],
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
        self.assertTrue(all(r["notnull"] == 1 for r in info))
        self.assertEqual(
            conn.execute("PRAGMA foreign_key_list(retired_stage_task_ids)").fetchall(),
            [],
        )
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='retired_stage_task_ids'"
        ).fetchone()[0]
        self.assertIn("UNIQUE (run_id, stage)", " ".join(ddl.split()))
        self.assertNotIn("REFERENCES", ddl.upper())

        row = dict(
            conn.execute(
                "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?", (sid,)
            ).fetchone()
        )
        self.assertEqual(row["stage_task_id"], sid)
        self.assertEqual(row["run_id"], run_id)
        self.assertEqual(row["stage"], stage)
        self.assertEqual(row["original_created_at"], CREATED_AT)
        self.assertEqual(row["retired_at"], "2026-12-24T12:00:00Z")
        self.assertEqual(row["delete_operation_id"], op_id)
        self.assertEqual(row["reason_code"], "stage_task_delete")

        digest_input = {
            "stage_task_id": sid,
            "run_id": run_id,
            "stage": stage,
            "measurement_type": "cable_loss",
            "formal_result_schema_version": "1.0",
            "original_created_at": CREATED_AT,
            "delivery_status": "MEASURING",
            "retired_at": row["retired_at"],
            "delete_operation_id": op_id,
            "reason_code": "stage_task_delete",
            "deleted_row_counts": counts_before,
        }
        canonical = json.dumps(
            digest_input,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        self.assertEqual(len(digest_input), 11)
        self.assertEqual(row["audit_digest"], hashlib.sha256(canonical).hexdigest())


class S12N4PublishIntentFinalizedSchemaTests(unittest.TestCase):
    """S1.2-N4 定版：publish_intents 列/约束/3 个 partial unique index 与非定版写前拒绝。"""

    FIXED_NOT_NULL = (
        "stage_task_id", "run_id", "measurement_type", "stage", "created_at",
        "schema_version", "formal_status", "operation_id", "status", "updated_at",
    )
    PRECOMPUTED_NULLABLE = (
        "measurement_id", "result_path", "staging_path", "planned_sha256",
        "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
    )

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.path = self.root / "schema.sqlite3"
        self.connection = _open(self.path)
        self.addCleanup(self.connection.close)
        _insert_stage(self.connection, "cable_loss")
        _insert_stage(self.connection, "driver_mapping")
        _insert_stage(self.connection, "amplifier")
        self.connection.commit()

    def _row(self, stage="cable_loss", operation_id="op-1", **overrides):
        measurement_type, schema_version = STAGE_MAP[stage]
        measurement_id = f"{stage}_" + hashlib.sha256(
            f"{operation_id}-{stage}".encode("utf-8")
        ).hexdigest()[:32]
        values = {
            "stage_task_id": f"{RUN_ID}:{stage}",
            "run_id": RUN_ID,
            "measurement_type": measurement_type,
            "stage": stage,
            "created_at": CREATED_AT,
            "schema_version": schema_version,
            "formal_status": "completed",
            "operation_id": operation_id,
            "status": "pending",
            "updated_at": CREATED_AT,
            "measurement_id": measurement_id,
            "result_path": f"test_results/{stage}/{measurement_id}.json",
            "staging_path": (
                f"test_results/{stage}/.resume_staging/"
                f"{measurement_id}.{operation_id}.tmp.json"
            ),
            "planned_sha256": hashlib.sha256(b"body").hexdigest(),
            "size_bytes": 4,
            "source_rounds": '{"1.0":1}',
            "source_rounds_digest": hashlib.sha256(b"rounds").hexdigest(),
            "points_digest": hashlib.sha256(b"points").hexdigest(),
            "reason": None,
        }
        values.update(overrides)
        return values

    def _unresolved_all_null(self, operation_id="op-u", **overrides):
        row_overrides = {"status": "unresolved", "reason": "missing_source_round", **overrides}
        values = self._row(operation_id=operation_id, **row_overrides)
        for name in self.PRECOMPUTED_NULLABLE:
            if name not in overrides:
                values[name] = None
        return values

    def _insert(self, values):
        columns = tuple(values)
        sql = (
            f"INSERT INTO publish_intents ({', '.join(columns)}) VALUES "
            f"({', '.join(':' + name for name in columns)})"
        )
        self.connection.execute(sql, values)

    def test_exact_19_columns_notnull_and_primary_key_and_no_body_column(self):
        info = self.connection.execute("PRAGMA table_info(publish_intents)").fetchall()
        by_name = {row["name"]: row for row in info}
        self.assertEqual(
            set(by_name), set(self.FIXED_NOT_NULL) | set(self.PRECOMPUTED_NULLABLE) | {"reason"}
        )
        self.assertEqual(len(info), 19)
        for name in self.FIXED_NOT_NULL:
            self.assertEqual(by_name[name]["notnull"], 1, name)
            self.assertNotIn(by_name[name]["type"], ("BLOB",), name)
        for name in (*self.PRECOMPUTED_NULLABLE, "reason"):
            self.assertEqual(by_name[name]["notnull"], 0, name)
        self.assertEqual(by_name["size_bytes"]["type"], "INTEGER")
        for name in ("measurement_id", "result_path", "staging_path", "planned_sha256", "source_rounds", "source_rounds_digest", "points_digest", "reason"):
            self.assertEqual(by_name[name]["type"], "TEXT", name)
        pk_columns = [
            row["name"]
            for row in sorted(info, key=lambda item: item["pk"]) if row["pk"]
        ]
        self.assertEqual(pk_columns, ["stage_task_id", "operation_id"])
        # 无外键指向墓碑表，也没有正文列
        ddl = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'publish_intents'"
        ).fetchone()[0].lower()
        self.assertNotIn("retired_stage_task_ids", ddl)
        self.assertNotIn("body", ddl.split("(")[1].split(")")[0])
        self.assertNotIn("content", ddl)

    def test_three_partial_unique_index_columns_and_predicates(self):
        expected = {
            "idx_publish_intents_measurement": (
                ["stage_task_id", "stage", "measurement_id"], "measurement_id IS NOT NULL"
            ),
            "idx_publish_intents_result_path": (
                ["stage_task_id", "result_path"], "result_path IS NOT NULL"
            ),
            "idx_publish_intents_staging_path": (
                ["stage_task_id", "staging_path"], "staging_path IS NOT NULL"
            ),
        }
        found = {
            row["name"]: row
            for row in self.connection.execute("PRAGMA index_list(publish_intents)").fetchall()
            if row["name"] in expected
        }
        self.assertEqual(set(found), set(expected))
        for name, (columns, predicate) in expected.items():
            self.assertEqual(found[name]["unique"], 1)
            self.assertEqual(found[name]["partial"], 1)
            idx_info = self.connection.execute(f"PRAGMA index_info({name})").fetchall()
            self.assertEqual([r["name"] for r in idx_info], columns)
            sql = self.connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)
            ).fetchone()[0]
            where_clause = sql.split("WHERE", 1)[1].strip()
            self.assertEqual(where_clause, predicate)
            self.assertIn(f"ON publish_intents ({', '.join(columns)})", sql)

        # 同非空三元组（含不同 operation_id）拒绝；多个全 NULL unresolved 不互相冲突；跨阶段同 measurement_id 不冲突
        base = self._row("cable_loss", "op-a")
        self._insert(base)
        for op_id in ("op-b", "op-c", "op-d"):
            with self.subTest(unique_case=op_id):
                with self.assertRaises(sqlite3.IntegrityError):
                    self._insert(dict(base, operation_id=op_id))
        for idx in range(3):
            self._insert(self._unresolved_all_null(operation_id=f"null-u-{idx}"))
        driver_same_id = self._row(
            "driver_mapping", "op-driver-same", measurement_id=base["measurement_id"],
            result_path=f"test_results/driver_mapping/{base['measurement_id']}.json",
            staging_path=f"test_results/driver_mapping/.resume_staging/{base['measurement_id']}.op-driver-same.tmp.json",
        )
        self._insert(driver_same_id)
        self.connection.commit()

    def test_reason_check_precomputed_null_matrix_and_statuses(self):
        for status in ("pending", "registered"):
            for reason in (None, "operator_note"):
                self._insert(self._row("cable_loss", f"{status}-{reason}", status=status, reason=reason))
        # unresolved 非空 reason + 全 NULL / 全 NOT NULL 合法
        self._insert(self._unresolved_all_null("u-null", reason="source_round_conflict"))
        self._insert(self._row("cable_loss", "u-full", status="unresolved", reason="publish_digest_conflict"))

        # unresolved reason NULL/空/纯空白均拒绝
        for bad_reason in (None, "", "   ", "\t\n"):
            with self.subTest(bad_reason=bad_reason):
                with self.assertRaises(sqlite3.IntegrityError):
                    self._insert(self._unresolved_all_null(f"u-bad-r-{bad_reason!r}", reason=bad_reason))

        # pending/registered 任一预计算列 NULL 均拒绝；unresolved 部分 NULL 混合拒绝
        for status in ("pending", "registered"):
            for column in self.PRECOMPUTED_NULLABLE:
                with self.subTest(status=status, null_col=column):
                    with self.assertRaises(sqlite3.IntegrityError):
                        self._insert(self._row("cable_loss", f"n-{status}-{column}", status=status, **{column: None}))
        for column in self.PRECOMPUTED_NULLABLE:
            with self.subTest(unresolved_partial_null=column):
                with self.assertRaises(sqlite3.IntegrityError):
                    self._insert(self._unresolved_all_null(f"u-partial-{column}", **{column: self._row()[column]}))

        # 状态/身份/路径/measurement_id 伪造、schema 映射不符均拒绝
        for bad in (
            self._row("cable_loss", "bad-status", status="unknown"),
            self._row("cable_loss", "bad-stage-task", stage_task_id=f"{RUN_ID}:amplifier"),
            self._row("cable_loss", "bad-schema-map", schema_version="2.0"),
            self._row("cable_loss", "bad-formal-status", formal_status="partial"),
            self._row("cable_loss", "bad-size", size_bytes=0),
            self._row("cable_loss", "bad-sha", planned_sha256="A" * 64),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                self._insert(bad)
        self.connection.rollback()

    def test_fixed_metadata_not_null_constraints_enforced(self):
        for column in self.FIXED_NOT_NULL:
            with self.subTest(column=column):
                values = self._row("cable_loss", f"nn-{column}")
                values[column] = None
                with self.assertRaises(sqlite3.IntegrityError):
                    self._insert(values)

    def test_create_resume_schema_refuses_non_current_versions_without_touching_db(self):
        import sqlite3 as sqlite_mod

        for bad_version in ("1", "2", "999"):
            db = self.root / f"old-{bad_version}.sqlite3"
            raw = sqlite_mod.connect(str(db), isolation_level=None)
            try:
                raw.execute("PRAGMA journal_mode=WAL")
                resume_schema.create_resume_schema(raw)
                raw.execute("UPDATE resume_meta SET value=? WHERE key='schema_version'", (bad_version,))
                raw.close()
                raw = sqlite_mod.connect(str(db), isolation_level=None)
                wal = db.with_name(db.name + "-wal")
                shm = db.with_name(db.name + "-shm")
                # 触发一次查询使 WAL/SHM 伴随文件真实创建（raw 保持打开期间不消失）后再取基线
                raw.execute("PRAGMA journal_mode=WAL").fetchall()
                raw.execute("SELECT value FROM resume_meta").fetchall()

                def snapshot():
                    return {
                        p.name: (p.exists(), hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None)
                        for p in (db, wal, shm)
                    }

                before = snapshot()
                with self.assertRaises(resume_schema.ResumeSchemaError):
                    resume_schema.create_resume_schema(raw)
                self.assertEqual(snapshot(), before)
            finally:
                raw.close()


if __name__ == "__main__":
    unittest.main()
