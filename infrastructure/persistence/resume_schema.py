"""断点续测阶段任务分区 SQLite schema（S1.2 首次创建基础表）。

本模块只负责数据库结构，不承载业务判定：

- 同一运行容器目录下共用一个续测 SQLite 库；所有任务级表都带 ``stage_task_id``，
  主键/唯一约束包含 ``stage_task_id``，一个阶段任务只读写自己的行。
- ``stage_tasks`` 冻结阶段任务身份、固定正式结果元数据与交付状态；``delivery_states``
  是同一交付状态的只读镜像（由触发器同步），写入口仍是 ``stage_tasks``。
- ``TaskDeliveryStatus``（含 ``REPAIRING``/``delivery_reason``）基础列与发布意图基础
  schema 在本步创建；后续状态/意图 schema 的修改或扩展只由 S4.1 执行。
- 冻结配置/校准正文存于 ``frozen_documents``，以数据库内正文和 SHA-256 为恢复权威；
  来源路径只作追溯。
- 日志/同步/忙等待参数不在此写死，由策略注入（见 S1.3 的存储策略）。
- ``retired_stage_task_ids`` 为 schema ``"2"`` 新增的容器级删除墓碑表（8 列、无外键、
  不加入 ``TASK_SCOPED_TABLES``，以 ``stage_task_id`` 关联持久保留已删身份与审计摘要）。

SQL 中的 CHECK 只依赖单行事实；跨表一致（例如点属于阶段任务、坐标与阶段类型匹配）
由 ``sqlite_resume_store`` 在同一事务内校验，外键同时提供最后一道约束。
"""

from __future__ import annotations

import sqlite3
from typing import Iterable

from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    TASK_SCOPED_TABLES,
    TASK_DELIVERY_STATUS_VALUES,
)


RESUME_SCHEMA_VERSION = "3"
RESUME_META_TABLE = "resume_meta"
RETIRED_STAGE_TASKS_TABLE = "retired_stage_task_ids"
RESUME_META_SCHEMA_KEY = "schema_version"

_TASK_DELIVERY_CHECK = "('" + "', '".join(TASK_DELIVERY_STATUS_VALUES) + "')"
_STAGE_CHECK = "('" + "', '".join(
    (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER)
) + "')"
_TIMESTAMP_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
    "T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"
)
_TIMESTAMP_CHECK = f"GLOB '{_TIMESTAMP_GLOB}'"
_SHA256_CHECK = "length({name}) = 64 AND {name} NOT GLOB '*[^0-9a-f]*'"

_STAGE_MAPPING_CHECK = (
    "("
    f"(stage = '{STAGE_CABLE_LOSS}' AND measurement_type = 'cable_loss' "
    "AND formal_result_schema_version = '1.0') OR "
    f"(stage = '{STAGE_DRIVER_MAPPING}' AND measurement_type = 'driver_power_mapping' "
    "AND formal_result_schema_version = '2.0') OR "
    f"(stage = '{STAGE_AMPLIFIER}' AND measurement_type = 'amplifier' "
    "AND formal_result_schema_version = '1.0')"
    ")"
)

_PUBLISH_STAGE_MAPPING_CHECK = (
    "("
    "(stage = 'cable_loss' AND measurement_type = 'cable_loss' AND schema_version = '1.0') OR "
    "(stage = 'driver_mapping' AND measurement_type = 'driver_power_mapping' AND schema_version = '2.0') OR "
    "(stage = 'amplifier' AND measurement_type = 'amplifier' AND schema_version = '1.0')"
    ")"
)

_MEASUREMENT_COORDINATE_CHECK = (
    "("
    "(measurement_type = 'cable_loss' AND path IS NOT NULL "
    "AND target_input_dbm IS NULL AND power_dbm IS NULL) OR "
    "(measurement_type = 'driver_power_mapping' AND path IS NULL "
    "AND target_input_dbm IS NOT NULL AND power_dbm IS NULL) OR "
    "(measurement_type = 'amplifier' AND path IS NULL "
    "AND target_input_dbm IS NULL AND power_dbm IS NOT NULL)"
    ")"
)

_POINT_KIND_CHECK = (
    f"('{POINT_KIND_TARGET}', '{POINT_KIND_DRIVER_RAW}')"
)
_POINT_KIND_COORDINATE_CHECK = (
    "("
    f"(point_kind = '{POINT_KIND_TARGET}' AND source_power_dbm IS NULL "
    "AND source_key = '' AND "
    f"{_MEASUREMENT_COORDINATE_CHECK}) OR "
    f"(point_kind = '{POINT_KIND_DRIVER_RAW}' "
    "AND measurement_type = 'driver_power_mapping' "
    "AND source_power_dbm IS NOT NULL AND source_key <> '' "
    "AND path IS NULL AND path_key = '' "
    "AND target_input_dbm IS NULL AND target_key = '' "
    "AND power_dbm IS NULL AND power_key = '')"
    ")"
)

_SCAN_ROUND_STATUS_CHECK = (
    "status IN ('in_progress', 'completed', 'protection_aborted', 'interrupted')"
)
_ATTEMPT_OUTCOME_CHECK = (
    "outcome IN ('active', 'stopped', 'interrupted', 'protection_aborted', 'completed')"
)
_INTERRUPTION_KIND_CHECK = (
    "kind IN ('manual_stop', 'normal_exit', 'communication_error', "
    "'abnormal_exit', 'protection_triggered', 'write_failure')"
)
_FROZEN_KIND_CHECK = "kind IN ('config', 'calibration')"
_PUBLISH_INTENT_STATUS_CHECK = "status IN ('pending', 'unresolved', 'registered')"


SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS {RESUME_META_TABLE} (
        key TEXT NOT NULL PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS stage_tasks (
        stage_task_id TEXT NOT NULL PRIMARY KEY,
        run_id TEXT NOT NULL CHECK (
            length(run_id) BETWEEN 1 AND 100
            AND run_id GLOB '[A-Za-z0-9][A-Za-z0-9._-]*'
            AND instr(run_id, ':') = 0
        ),
        stage TEXT NOT NULL CHECK (stage IN {_STAGE_CHECK}),
        created_at TEXT NOT NULL CHECK (created_at {_TIMESTAMP_CHECK}),
        measurement_type TEXT NOT NULL CHECK (
            measurement_type IN ('cable_loss', 'driver_power_mapping', 'amplifier')
        ),
        formal_result_schema_version TEXT NOT NULL CHECK (
            formal_result_schema_version IN ('1.0', '2.0')
        ),
        formal_result_status TEXT NOT NULL CHECK (formal_result_status = 'completed'),
        delivery_status TEXT NOT NULL CHECK (delivery_status IN {_TASK_DELIVERY_CHECK}),
        delivery_reason TEXT CHECK (
            delivery_reason IS NULL OR length(trim(delivery_reason)) > 0
        ),
        display_name TEXT CHECK (
            display_name IS NULL OR length(trim(display_name)) > 0
        ),
        planned_frequencies_json TEXT NOT NULL CHECK (
            length(planned_frequencies_json) > 0
        ),
        planned_paths_json TEXT NOT NULL CHECK (length(planned_paths_json) > 0),
        planned_target_inputs_json TEXT NOT NULL CHECK (
            length(planned_target_inputs_json) > 0
        ),
        planned_power_points_json TEXT NOT NULL CHECK (
            length(planned_power_points_json) > 0
        ),
        planned_points_total INTEGER NOT NULL CHECK (planned_points_total >= 1),
        UNIQUE (run_id, stage),
        CHECK (stage_task_id = run_id || ':' || stage),
        CHECK ({_STAGE_MAPPING_CHECK})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS points (
        stage_task_id TEXT NOT NULL,
        scan_round INTEGER NOT NULL CHECK (scan_round >= 1),
        measurement_type TEXT NOT NULL CHECK (
            measurement_type IN ('cable_loss', 'driver_power_mapping', 'amplifier')
        ),
        point_kind TEXT NOT NULL CHECK (point_kind IN {_POINT_KIND_CHECK}),
        frequency_ghz REAL NOT NULL CHECK (frequency_ghz > 0),
        path TEXT CHECK (path IS NULL OR path IN ('path1', 'path2')),
        target_input_dbm REAL,
        power_dbm REAL,
        source_power_dbm REAL,
        path_key TEXT NOT NULL,
        target_key TEXT NOT NULL,
        power_key TEXT NOT NULL,
        source_key TEXT NOT NULL,
        valid INTEGER NOT NULL CHECK (valid IN (0, 1)),
        complete INTEGER NOT NULL CHECK (complete IN (0, 1)),
        values_json TEXT NOT NULL CHECK (length(values_json) > 0),
        committed_at TEXT NOT NULL CHECK (committed_at {_TIMESTAMP_CHECK}),
        PRIMARY KEY (
            stage_task_id, scan_round, frequency_ghz,
            path_key, target_key, power_key, point_kind, source_key
        ),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK ((path IS NULL) = (path_key = '')),
        CHECK ((target_input_dbm IS NULL) = (target_key = '')),
        CHECK ((power_dbm IS NULL) = (power_key = '')),
        CHECK ((source_power_dbm IS NULL) = (source_key = '')),
        CHECK ({_POINT_KIND_COORDINATE_CHECK})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS progress_snapshots (
        stage_task_id TEXT NOT NULL PRIMARY KEY,
        scan_round INTEGER NOT NULL CHECK (scan_round >= 1),
        planned_points_total INTEGER NOT NULL CHECK (planned_points_total >= 0),
        committed_valid_points INTEGER NOT NULL CHECK (committed_valid_points >= 0),
        last_scan_round INTEGER,
        last_frequency_ghz REAL,
        last_point_kind TEXT CHECK (
            last_point_kind IS NULL OR last_point_kind IN {_POINT_KIND_CHECK}
        ),
        last_path TEXT CHECK (last_path IS NULL OR last_path IN ('path1', 'path2')),
        last_target_input_dbm REAL,
        last_power_dbm REAL,
        last_source_power_dbm REAL,
        last_valid_points INTEGER,
        updated_at TEXT NOT NULL CHECK (updated_at {_TIMESTAMP_CHECK}),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (committed_valid_points <= planned_points_total),
        CHECK (
            last_valid_points IS NULL
            OR last_valid_points = committed_valid_points
        ),
        CHECK (
            (last_scan_round IS NULL AND last_frequency_ghz IS NULL
             AND last_point_kind IS NULL AND last_path IS NULL
             AND last_target_input_dbm IS NULL AND last_power_dbm IS NULL
             AND last_source_power_dbm IS NULL AND last_valid_points IS NULL)
            OR
            (last_scan_round IS NOT NULL AND last_frequency_ghz IS NOT NULL
             AND last_point_kind IS NOT NULL AND last_valid_points IS NOT NULL)
        ),
        CHECK (
            (last_source_power_dbm IS NULL)
            = (last_point_kind IS NULL OR last_point_kind = '{POINT_KIND_TARGET}')
        ),
        CHECK (
            last_point_kind IS NULL
            OR last_point_kind <> '{POINT_KIND_DRIVER_RAW}'
            OR (last_path IS NULL AND last_target_input_dbm IS NULL
                AND last_power_dbm IS NULL)
        )
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS completion_markers (
        stage_task_id TEXT NOT NULL,
        scan_round INTEGER NOT NULL CHECK (scan_round >= 1),
        completed_paths_json TEXT NOT NULL CHECK (length(completed_paths_json) > 0),
        completed_path_frequencies_json TEXT NOT NULL
            CHECK (length(completed_path_frequencies_json) > 0),
        completed_frequencies_json TEXT NOT NULL
            CHECK (length(completed_frequencies_json) > 0),
        completed_target_points_json TEXT NOT NULL
            CHECK (length(completed_target_points_json) > 0),
        updated_at TEXT NOT NULL CHECK (updated_at {_TIMESTAMP_CHECK}),
        PRIMARY KEY (stage_task_id, scan_round),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS scan_rounds (
        stage_task_id TEXT NOT NULL,
        scan_round INTEGER NOT NULL CHECK (scan_round >= 1),
        status TEXT NOT NULL CHECK ({_SCAN_ROUND_STATUS_CHECK}),
        started_at TEXT NOT NULL CHECK (started_at {_TIMESTAMP_CHECK}),
        ended_at TEXT CHECK (ended_at IS NULL OR ended_at {_TIMESTAMP_CHECK}),
        protection_triggered INTEGER NOT NULL CHECK (protection_triggered IN (0, 1)),
        PRIMARY KEY (stage_task_id, scan_round),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (
            (status = 'in_progress' AND ended_at IS NULL AND protection_triggered = 0)
            OR (status = 'completed' AND ended_at IS NOT NULL AND protection_triggered = 0)
            OR (status = 'interrupted' AND protection_triggered = 0)
            OR (status = 'protection_aborted' AND protection_triggered = 1)
        ),
        CHECK (ended_at IS NULL OR ended_at >= started_at)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS frozen_documents (
        stage_task_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK ({_FROZEN_KIND_CHECK}),
        schema_version TEXT NOT NULL CHECK (length(trim(schema_version)) > 0),
        sha256 TEXT NOT NULL CHECK ({_SHA256_CHECK.format(name='sha256')}),
        byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
        source_path TEXT CHECK (source_path IS NULL OR length(trim(source_path)) > 0),
        body BLOB NOT NULL,
        created_at TEXT NOT NULL CHECK (created_at {_TIMESTAMP_CHECK}),
        PRIMARY KEY (stage_task_id, kind),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (byte_size = length(body))
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS attempts (
        stage_task_id TEXT NOT NULL,
        attempt_id INTEGER NOT NULL CHECK (attempt_id >= 1),
        started_at TEXT NOT NULL CHECK (started_at {_TIMESTAMP_CHECK}),
        ended_at TEXT CHECK (ended_at IS NULL OR ended_at {_TIMESTAMP_CHECK}),
        outcome TEXT NOT NULL CHECK ({_ATTEMPT_OUTCOME_CHECK}),
        PRIMARY KEY (stage_task_id, attempt_id),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (ended_at IS NULL OR ended_at >= started_at),
        CHECK (
            (outcome = 'active' AND ended_at IS NULL)
            OR (outcome IN ('completed', 'stopped', 'protection_aborted')
                AND ended_at IS NOT NULL)
            OR (outcome = 'interrupted')
        )
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS interruptions (
        stage_task_id TEXT NOT NULL,
        attempt_id INTEGER NOT NULL CHECK (attempt_id >= 1),
        started_at TEXT NOT NULL CHECK (started_at {_TIMESTAMP_CHECK}),
        interrupted_at TEXT CHECK (
            interrupted_at IS NULL OR interrupted_at {_TIMESTAMP_CHECK}
        ),
        time_known INTEGER NOT NULL CHECK (time_known IN (0, 1)),
        reason_known INTEGER NOT NULL CHECK (reason_known IN (0, 1)),
        kind TEXT CHECK (kind IS NULL OR ({_INTERRUPTION_KIND_CHECK})),
        abnormal INTEGER NOT NULL CHECK (abnormal IN (0, 1)),
        recovery_position_json TEXT CHECK (
            recovery_position_json IS NULL OR length(recovery_position_json) > 0
        ),
        PRIMARY KEY (stage_task_id, attempt_id),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (interrupted_at IS NULL OR interrupted_at >= started_at),
        CHECK (
            (time_known = 1 AND interrupted_at IS NOT NULL)
            OR (time_known = 0 AND interrupted_at IS NULL)
        ),
        CHECK (
            (reason_known = 1 AND kind IS NOT NULL)
            OR (reason_known = 0 AND kind IS NULL)
        ),
        CHECK (reason_known = 1 OR abnormal = 1),
        CHECK (time_known = 1 OR abnormal = 1)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS recoveries (
        stage_task_id TEXT NOT NULL,
        attempt_id INTEGER NOT NULL CHECK (attempt_id >= 1),
        resumed_at TEXT NOT NULL CHECK (resumed_at {_TIMESTAMP_CHECK}),
        start_position_json TEXT NOT NULL CHECK (length(start_position_json) > 0),
        explicit_continue INTEGER NOT NULL CHECK (explicit_continue = 1),
        safety_check_id TEXT NOT NULL CHECK (length(trim(safety_check_id)) > 0),
        protection_rescan INTEGER NOT NULL CHECK (protection_rescan IN (0, 1)),
        PRIMARY KEY (stage_task_id, attempt_id),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS protection_states (
        stage_task_id TEXT NOT NULL PRIMARY KEY,
        triggered INTEGER NOT NULL CHECK (triggered IN (0, 1)),
        active INTEGER NOT NULL CHECK (active IN (0, 1)),
        operator_cleared INTEGER NOT NULL CHECK (operator_cleared IN (0, 1)),
        -- ``armed`` 是显式持久化的保护风险窗口标记（测量扫描期间为 1）；与触发/清除
        -- 正交，用于区分“已知未触发”与“保护状态未确认”。旧 schema 缺列时读写按列
        -- 存在性兼容：不建列也不回填，读出的保护适用事实按不可确认（armed=True）处理。
        armed INTEGER NOT NULL DEFAULT 0 CHECK (armed IN (0, 1)),
        trigger_reason TEXT CHECK (
            trigger_reason IS NULL OR length(trim(trigger_reason)) > 0
        ),
        triggered_round INTEGER CHECK (triggered_round IS NULL OR triggered_round >= 1),
        triggered_point_json TEXT CHECK (
            triggered_point_json IS NULL OR length(triggered_point_json) > 0
        ),
        cleared_at TEXT CHECK (cleared_at IS NULL OR cleared_at {_TIMESTAMP_CHECK}),
        updated_at TEXT NOT NULL CHECK (updated_at {_TIMESTAMP_CHECK}),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (
            (triggered = 0 AND active = 0 AND operator_cleared = 0
             AND trigger_reason IS NULL AND triggered_round IS NULL
             AND triggered_point_json IS NULL AND cleared_at IS NULL)
            OR
            (triggered = 1 AND trigger_reason IS NOT NULL
             AND length(trim(trigger_reason)) > 0
             AND triggered_round IS NOT NULL AND triggered_point_json IS NOT NULL
             AND ((active = 1 AND operator_cleared = 0 AND cleared_at IS NULL)
                  OR (active = 0 AND operator_cleared = 1 AND cleared_at IS NOT NULL)))
        )
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS delivery_states (
        stage_task_id TEXT NOT NULL PRIMARY KEY,
        delivery_status TEXT NOT NULL CHECK (delivery_status IN {_TASK_DELIVERY_CHECK}),
        delivery_reason TEXT CHECK (
            delivery_reason IS NULL OR length(trim(delivery_reason)) > 0
        ),
        updated_at TEXT NOT NULL CHECK (updated_at {_TIMESTAMP_CHECK}),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS publish_intents (
        stage_task_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        measurement_type TEXT NOT NULL,
        stage TEXT NOT NULL CHECK (stage IN {_STAGE_CHECK}),
        created_at TEXT NOT NULL CHECK (created_at {_TIMESTAMP_CHECK}),
        schema_version TEXT NOT NULL CHECK (length(trim(schema_version)) > 0),
        formal_status TEXT NOT NULL CHECK (formal_status = 'completed'),
        operation_id TEXT NOT NULL CHECK (length(trim(operation_id)) > 0),
        status TEXT NOT NULL CHECK ({_PUBLISH_INTENT_STATUS_CHECK}),
        updated_at TEXT NOT NULL CHECK (updated_at {_TIMESTAMP_CHECK}),
        measurement_id TEXT,
        result_path TEXT,
        staging_path TEXT,
        planned_sha256 TEXT CHECK (
            planned_sha256 IS NULL OR ({_SHA256_CHECK.format(name='planned_sha256')})
        ),
        size_bytes INTEGER CHECK (size_bytes IS NULL OR size_bytes > 0),
        source_rounds TEXT CHECK (source_rounds IS NULL OR length(trim(source_rounds)) > 0),
        source_rounds_digest TEXT CHECK (
            source_rounds_digest IS NULL OR ({_SHA256_CHECK.format(name='source_rounds_digest')})
        ),
        points_digest TEXT CHECK (
            points_digest IS NULL OR ({_SHA256_CHECK.format(name='points_digest')})
        ),
        reason TEXT CHECK (
            reason IS NULL
            OR length(trim(reason, ' ' || char(9) || char(10) || char(13))) > 0
        ),
        PRIMARY KEY (stage_task_id, operation_id),
        FOREIGN KEY (stage_task_id) REFERENCES stage_tasks (stage_task_id)
            ON DELETE CASCADE,
        CHECK (stage_task_id = run_id || ':' || stage),
        CHECK ({_PUBLISH_STAGE_MAPPING_CHECK}),
        CHECK (measurement_id IS NULL OR length(trim(measurement_id)) > 0),
        CHECK (
            (status = 'unresolved' AND reason IS NOT NULL
             AND length(trim(reason, ' ' || char(9) || char(10) || char(13))) > 0
             AND ((measurement_id IS NULL AND result_path IS NULL AND staging_path IS NULL
                   AND planned_sha256 IS NULL AND size_bytes IS NULL AND source_rounds IS NULL
                   AND source_rounds_digest IS NULL AND points_digest IS NULL)
                  OR (measurement_id IS NOT NULL AND result_path IS NOT NULL
                      AND staging_path IS NOT NULL AND planned_sha256 IS NOT NULL
                      AND size_bytes IS NOT NULL AND source_rounds IS NOT NULL
                      AND source_rounds_digest IS NOT NULL AND points_digest IS NOT NULL)))
            OR
            (status IN ('pending', 'registered')
             AND measurement_id IS NOT NULL AND result_path IS NOT NULL
             AND staging_path IS NOT NULL AND planned_sha256 IS NOT NULL
             AND size_bytes IS NOT NULL AND source_rounds IS NOT NULL
             AND source_rounds_digest IS NOT NULL AND points_digest IS NOT NULL)
        )
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_publish_intents_measurement "
    "ON publish_intents (stage_task_id, stage, measurement_id) "
    "WHERE measurement_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_publish_intents_result_path "
    "ON publish_intents (stage_task_id, result_path) WHERE result_path IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_publish_intents_staging_path "
    "ON publish_intents (stage_task_id, staging_path) WHERE staging_path IS NOT NULL",
    f"""
    CREATE TABLE IF NOT EXISTS {RETIRED_STAGE_TASKS_TABLE} (
        stage_task_id TEXT NOT NULL PRIMARY KEY,
        run_id TEXT NOT NULL,
        stage TEXT NOT NULL CHECK (stage IN {_STAGE_CHECK}),
        original_created_at TEXT NOT NULL CHECK (
            original_created_at {_TIMESTAMP_CHECK}
        ),
        retired_at TEXT NOT NULL CHECK (retired_at {_TIMESTAMP_CHECK}),
        delete_operation_id TEXT NOT NULL,
        reason_code TEXT NOT NULL CHECK (length(trim(reason_code)) > 0),
        audit_digest TEXT NOT NULL CHECK (
            {_SHA256_CHECK.format(name='audit_digest')}
        ),
        UNIQUE (run_id, stage),
        CHECK (stage_task_id = run_id || ':' || stage)
    )
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_points_stage_round
        ON points (stage_task_id, scan_round)
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_frozen_documents_stage
        ON frozen_documents (stage_task_id)
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS stage_tasks_delivery_insert
    AFTER INSERT ON stage_tasks
    BEGIN
        INSERT INTO delivery_states (
            stage_task_id, delivery_status, delivery_reason, updated_at
        ) VALUES (
            NEW.stage_task_id, NEW.delivery_status, NEW.delivery_reason, NEW.created_at
        );
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS stage_tasks_delivery_update
    AFTER UPDATE OF delivery_status, delivery_reason ON stage_tasks
    BEGIN
        UPDATE delivery_states SET
            delivery_status = NEW.delivery_status,
            delivery_reason = NEW.delivery_reason,
            updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        WHERE stage_task_id = NEW.stage_task_id;
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS stage_tasks_planned_grid_immutable
    BEFORE UPDATE OF planned_frequencies_json, planned_paths_json,
        planned_target_inputs_json, planned_power_points_json,
        planned_points_total ON stage_tasks
    BEGIN
        SELECT RAISE(ABORT, '冻结计划网格不可修改');
    END
    """,
)


class ResumeSchemaError(RuntimeError):
    """续测 SQLite schema 不完整、版本不受支持或初始化失败。"""

    def __init__(self, message: str, *, reason_code: str | None = None) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _existing_tables(connection: sqlite3.Connection) -> set[str]:
    """返回用户表集合（排除 ``sqlite_%`` 内部表）。"""
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def detect_schema_version(connection: sqlite3.Connection) -> str | None:
    """读取已登记 schema 版本；库为空或缺少元数据表/键时返回 ``None``。"""
    if RESUME_META_TABLE not in _existing_tables(connection):
        return None
    row = connection.execute(
        f"SELECT value FROM {RESUME_META_TABLE} WHERE key = ?",
        (RESUME_META_SCHEMA_KEY,),
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def _require_current_schema_version(connection: sqlite3.Connection) -> None:
    version = detect_schema_version(connection)
    if version is None or not version.strip():
        raise ResumeSchemaError(
            f"schema_version_missing: 续测 SQLite 库缺少 schema 版本登记（{version!r}）",
            reason_code="schema_version_missing",
        )
    if version != RESUME_SCHEMA_VERSION:
        raise ResumeSchemaError(
            f"version_unsupported: 续测 SQLite schema 版本不受支持: {version!r}，"
            f"期望 {RESUME_SCHEMA_VERSION}",
            reason_code="version_unsupported",
        )


def create_resume_schema(connection: sqlite3.Connection) -> None:
    """空库先验版本后建表写当前版本；非空非当前版本在写前拒绝。

    - 真正无任何用户表的空库：在同一事务执行 ``SCHEMA_STATEMENTS`` 并写入当前版本。
    - 非空库：先读 ``detect_schema_version``，缺版本/空白抛 ``schema_version_missing``，
      不等于当前版本（含 ``"1"``）抛 ``version_unsupported``；均不执行任何 DDL/DML。
      版本等于当前常量仅走 ``ensure_resume_schema`` 核验，不建表不改版本。
    """
    user_tables = _existing_tables(connection)
    if user_tables:
        _require_current_schema_version(connection)
        ensure_resume_schema(connection)
        return

    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in SCHEMA_STATEMENTS:
            connection.execute(statement)
        connection.execute(
            f"INSERT INTO {RESUME_META_TABLE} (key, value) VALUES (?, ?)",
            (RESUME_META_SCHEMA_KEY, RESUME_SCHEMA_VERSION),
        )
        ensure_resume_schema(connection)
    except (sqlite3.Error, ResumeSchemaError):
        if owns_transaction and connection.in_transaction:
            connection.rollback()
        raise
    if owns_transaction and connection.in_transaction:
        connection.commit()


def ensure_resume_schema(connection: sqlite3.Connection) -> None:
    """严格写门禁：要求当前版本且全部预期表（含墓碑表）存在；不建表不改版本。"""
    _require_current_schema_version(connection)
    existing = _existing_tables(connection)
    missing = [
        name for name in expected_table_names() if name not in existing
    ]
    if missing:
        raise ResumeSchemaError(
            "续测 SQLite 库缺少预期表: " + ", ".join(missing)
        )


def ensure_read_compatible_resume_schema(connection: sqlite3.Connection) -> None:
    """只读兼容门禁：允许已知旧版本或当前版本，只核元数据与 12 张基础表。

    不要求也不创建 ``retired_stage_task_ids``；对未知版本、缺版本或缺基础表抛
    ``ResumeSchemaError``（只读 SELECT，不执行任何写 PRAGMA/DDL/DML）。
    """
    version = detect_schema_version(connection)
    if version is None or not version.strip():
        raise ResumeSchemaError(
            f"schema_version_missing: 只读库缺少 schema 版本登记（{version!r}）",
            reason_code="schema_version_missing",
        )
    if version not in ("1", "2", RESUME_SCHEMA_VERSION):
        raise ResumeSchemaError(
            f"version_unsupported: 只读库版本不受支持: {version!r}",
            reason_code="version_unsupported",
        )
    existing = _existing_tables(connection)
    required = (RESUME_META_TABLE, *TASK_SCOPED_TABLES)
    missing = [name for name in required if name not in existing]
    if missing:
        raise ResumeSchemaError(
            "只读库缺少基础表: " + ", ".join(missing),
            reason_code="schema_tables_missing",
        )


def expected_table_names() -> tuple[str, ...]:
    """返回当前 schema 必须存在的表名（元数据表 + 12 任务表 + 墓碑表）。"""
    return (RESUME_META_TABLE, *TASK_SCOPED_TABLES, RETIRED_STAGE_TASKS_TABLE)


def statements() -> Iterable[str]:
    """按创建顺序返回全部 schema 语句，供只读检查与测试使用。"""
    return SCHEMA_STATEMENTS


__all__ = [
    "RESUME_META_SCHEMA_KEY",
    "RESUME_META_TABLE",
    "RESUME_SCHEMA_VERSION",
    "RETIRED_STAGE_TASKS_TABLE",
    "SCHEMA_STATEMENTS",
    "ResumeSchemaError",
    "create_resume_schema",
    "detect_schema_version",
    "ensure_read_compatible_resume_schema",
    "ensure_resume_schema",
    "expected_table_names",
    "statements",
]
