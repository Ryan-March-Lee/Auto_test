"""运行容器共置的续测 SQLite 存档适配器（S1.2 首次创建）。

本模块是阶段任务存档的持久化实现，遵循 S1.1 冻结契约：

- 一个运行容器目录共用一个续测 SQLite 库；所有任务级表按 ``stage_task_id`` 分区，
  每次事务/查询只读写目标阶段任务的行，不读写同一运行内其它阶段的任务。
- ``create_task`` 在同一事务写入阶段任务固定元数据、冻结配置/校准正文、初始
  ``TaskDeliveryStatus.MEASURING`` 与初始进度/标记；固定元数据只写一次。
- ``commit_point`` 在同一事务写入点、进度、完成标记与扫描轮次，返回最后成功提交位置；
  同一逻辑点在同一轮次的重试按稳定身份幂等，不重复计数。
- 冻结正文以库内字节和 SHA-256 为恢复权威；来源文件被修改、移动或删除不影响读取。
- 写操作前校验库结构完整性与冻结正文摘要。校验失败时只读查看仍可定位既有行，
  但所有写入与继续入口抛 :class:`ResumeStoreCorruptionError`。
- 日志模式、同步级别与忙等待时间由策略注入（本步不写死生产模式）。

本模块不启动测量、不连接仪器，也不依赖 Qt。
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from typing import Any, Callable, Iterator, Mapping, Union
from uuid import uuid4

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
    FrozenDocumentReference,
    PointCommitResult,
    ResumeTaskDetail,
    ResumeTaskSummary,
)
from application.ports.resume_store import (
    ResumeStoreCorruptionError,
    ResumeStoreError,
    ResumeStorePort,
)
from domain.resume.models import (
    DELIVERY_CONFLICT_REASON,
    FORMAL_RESULT_STATUS_COMPLETED,
    INITIAL_TASK_DELIVERY_STATUS,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    DeliveryTransitionDecision,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    ProtectionRecord,
    RecoveryPosition,
    RecoveryRecord,
    ResumeContractError,
    ResumeLifecycleState,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TASK_SCOPED_TABLES,
    TaskDeliveryStatus,
    amplifier_point_body_values_valid,
    evaluate_delivery_transition,
    evaluate_measurement_completion,
    driver_mapping_frequency_round_has_distinct_raw_support,
    parse_stage_task_id,
    select_amplifier_formal_rounds,
    select_driver_mapping_formal_rounds,
    select_formal_result_round,
    validate_run_id_for_resume,
    validate_utc_timestamp,
)
from infrastructure.persistence import resume_schema
from infrastructure.persistence.resume_files import canonical_json_bytes, sha256_bytes


PathLike = Union[str, Path]

_ALLOWED_JOURNAL_MODES = frozenset(
    {"DELETE", "TRUNCATE", "PERSIST", "MEMORY", "WAL", "OFF"}
)
_ALLOWED_SYNCHRONOUS = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})
_DELIVERY_CONFLICT_INTENT_ID = "delivery_conflict"


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_text(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _json_value(text: str) -> Any:
    if not isinstance(text, str):
        raise ResumeStoreError("存储的 JSON 列必须是文本")
    try:
        return json.loads(text)
    except ValueError as error:
        raise ResumeStoreError(f"存储的 JSON 列无法解析: {error}") from error


def _stored_values_have_measured_value(text: Any) -> bool:
    """判断库内点正文是否含本点实测值（不依赖字段名）。

    只接受非空 JSON 对象且至少一个值不是 JSON ``null``；空映射、全 ``null``、
    非对象形状或无法解析的正文都视为“没有该点数据”。
    """
    if not isinstance(text, str) or not text:
        return False
    try:
        payload = json.loads(text)
    except ValueError:
        return False
    if not isinstance(payload, dict) or not payload:
        return False
    return any(value is not None for value in payload.values())


def _number_key(value: float | None) -> str:
    return "" if value is None else repr(float(value))


def _coerce_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResumeStoreError(f"{label} 必须是数值")
    try:
        return float(value)
    except OverflowError as error:
        raise ResumeStoreError(f"{label} 必须是有限数值") from error


def _coerce_bool(value: Any, label: str) -> bool:
    if value not in (0, 1):
        raise ResumeStoreError(f"{label} 必须是 0/1")
    return bool(value)


# 驱放映射逐点正文（S2.3 冻结）与命中核验边界；持久化守卫独立复核，不信任调用方 facts。
_DRIVER_VALUE_SOURCE_POWER_DBM = "source_power_dbm"
_DRIVER_VALUE_DRIVER_OUTPUT_POWER_DBM = "driver_output_power_dbm"
_DRIVER_VALUE_GAIN_DB = "gain_db"
_DRIVER_VALUE_ANALYZER_RAW_DBM = "analyzer_raw_dbm"
_DRIVER_VALUE_TARGET_INPUT_POWER_DBM = "target_input_power_dbm"
_DRIVER_HIT_TOLERANCE_DB = 0.2
_DRIVER_SOURCE_EPSILON_DB = 1e-9
_DRIVER_HIT_TOLERANCE = _DRIVER_HIT_TOLERANCE_DB + _DRIVER_SOURCE_EPSILON_DB
_MAX_BUSY_TIMEOUT_MS = 2**31 - 1
_DRIVER_RAW_VALUE_KEYS = (
    _DRIVER_VALUE_SOURCE_POWER_DBM,
    _DRIVER_VALUE_DRIVER_OUTPUT_POWER_DBM,
    _DRIVER_VALUE_GAIN_DB,
    _DRIVER_VALUE_ANALYZER_RAW_DBM,
)
_DRIVER_TARGET_VALUE_KEYS = (
    _DRIVER_VALUE_TARGET_INPUT_POWER_DBM,
    _DRIVER_VALUE_SOURCE_POWER_DBM,
    _DRIVER_VALUE_DRIVER_OUTPUT_POWER_DBM,
    _DRIVER_VALUE_GAIN_DB,
)


def _driver_value_number(values: Mapping[str, Any], key: str) -> float:
    if key not in values:
        raise ResumeStoreError(f"驱放映射点正文缺少字段 {key}")
    value = values[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResumeStoreError(f"驱放映射点正文字段 {key} 必须是有限数值")
    try:
        number = float(value)
    except OverflowError as error:
        raise ResumeStoreError(
            f"驱放映射点正文字段 {key} 必须是有限数值"
        ) from error
    if not math.isfinite(number):
        raise ResumeStoreError(f"驱放映射点正文字段 {key} 必须是有限数值")
    return number


def _same_driver_number(left: float, right: float) -> bool:
    return abs(float(left) - float(right)) <= _DRIVER_SOURCE_EPSILON_DB


def _validate_driver_point_body(
    point: LogicalPointIdentity, values: Mapping[str, Any]
) -> None:
    """按点种类核验驱放映射正文完整业务字段、数值有限且与身份坐标一致。"""
    if not isinstance(values, dict):
        raise ResumeStoreError("驱放映射点正文必须是映射")
    if point.kind == POINT_KIND_DRIVER_RAW:
        keys = _DRIVER_RAW_VALUE_KEYS
    elif point.kind == POINT_KIND_TARGET:
        keys = _DRIVER_TARGET_VALUE_KEYS
    else:
        raise ResumeStoreError(f"未知驱放映射点种类: {point.kind!r}")
    numbers = {key: _driver_value_number(values, key) for key in keys}
    source = numbers[_DRIVER_VALUE_SOURCE_POWER_DBM]
    output = numbers[_DRIVER_VALUE_DRIVER_OUTPUT_POWER_DBM]
    gain = numbers[_DRIVER_VALUE_GAIN_DB]
    if not _same_driver_number(gain, output - source):
        raise ResumeStoreError("驱放映射点正文增益与输出/源功率不一致")
    if point.kind == POINT_KIND_DRIVER_RAW:
        if point.source_power_dbm is None or not _same_driver_number(
            source, point.source_power_dbm
        ):
            raise ResumeStoreError("驱放原始探测正文 source_power_dbm 与身份坐标不一致")
    else:
        target = numbers[_DRIVER_VALUE_TARGET_INPUT_POWER_DBM]
        if point.target_input_dbm is None or not _same_driver_number(
            target, point.target_input_dbm
        ):
            raise ResumeStoreError("驱放目标命中正文 target_input_power_dbm 与身份坐标不一致")
        if abs(output - target) > _DRIVER_HIT_TOLERANCE:
            raise ResumeStoreError("驱放目标命中正文输出功率超出目标命中容差")


def _driver_formal_point_relation_valid(
    selected_rounds: Mapping[float, ScanRound],
    points: tuple[CommittedPoint, ...],
    grid: PlannedMeasurementGrid,
) -> bool:
    """核验每个被选频点轮次内目标命中与同轮 raw probe 的数值对照关系。"""
    for frequency, selected_round in selected_rounds.items():
        if not driver_mapping_frequency_round_has_distinct_raw_support(
            points,
            frequency_ghz=frequency,
            scan_round=selected_round.scan_round,
            target_inputs_dbm=grid.target_inputs_dbm,
        ):
            return False
        raw_points = [
            item
            for item in points
            if item.point.kind == POINT_KIND_DRIVER_RAW
            and item.point.scan_round == selected_round.scan_round
            and _same_driver_number(item.point.frequency_ghz, frequency)
            and item.is_valid_measured_point
        ]
        if not raw_points:
            return False
        try:
            raw_rows = [
                (
                    _driver_value_number(item.values, _DRIVER_VALUE_SOURCE_POWER_DBM),
                    _driver_value_number(
                        item.values, _DRIVER_VALUE_DRIVER_OUTPUT_POWER_DBM
                    ),
                )
                for item in raw_points
            ]
            target_points = [
                item
                for item in points
                if item.point.kind == POINT_KIND_TARGET
                and item.point.scan_round == selected_round.scan_round
                and _same_driver_number(item.point.frequency_ghz, frequency)
                and item.is_valid_measured_point
                and item.point.target_input_dbm in set(grid.target_inputs_dbm)
            ]
            raw_sources = [row[0] for row in raw_rows]
            raw_min = min(raw_sources)
            raw_max = max(raw_sources)
            for target in grid.target_inputs_dbm:
                matching = [
                    item
                    for item in target_points
                    if item.point.target_input_dbm is not None
                    and _same_driver_number(item.point.target_input_dbm, target)
                ]
                if not matching:
                    return False
                for item in matching:
                    source = _driver_value_number(
                        item.values, _DRIVER_VALUE_SOURCE_POWER_DBM
                    )
                    output = _driver_value_number(
                        item.values, _DRIVER_VALUE_DRIVER_OUTPUT_POWER_DBM
                    )
                    target_body = _driver_value_number(
                        item.values, _DRIVER_VALUE_TARGET_INPUT_POWER_DBM
                    )
                    if abs(target_body - target) > _DRIVER_SOURCE_EPSILON_DB:
                        return False
                    if abs(output - target) > _DRIVER_HIT_TOLERANCE:
                        return False
                    if source < raw_min - _DRIVER_SOURCE_EPSILON_DB or source > (
                        raw_max + _DRIVER_SOURCE_EPSILON_DB
                    ):
                        return False
                    if not any(
                        _same_driver_number(raw_source, source)
                        and abs(raw_output - output) <= _DRIVER_HIT_TOLERANCE_DB
                        for raw_source, raw_output in raw_rows
                    ):
                        return False
        except ResumeStoreError:
            return False
    return True


class SqliteResumeStore(ResumeStorePort):
    """阶段任务分区 SQLite 存档的完整实现（读入口与写入口分离使用）。"""

    def __init__(
        self,
        database_path: PathLike,
        *,
        read_only: bool = False,
        create_schema: bool = True,
        journal_mode: str | None = None,
        synchronous: str | None = None,
        busy_timeout_ms: int | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self._path = Path(database_path)
        self._read_only = bool(read_only)
        self._journal_mode = self._check_choice(
            journal_mode, _ALLOWED_JOURNAL_MODES, "journal_mode"
        )
        self._synchronous = self._check_choice(
            synchronous, _ALLOWED_SYNCHRONOUS, "synchronous"
        )
        if busy_timeout_ms is not None:
            if (
                isinstance(busy_timeout_ms, bool)
                or not isinstance(busy_timeout_ms, int)
                or busy_timeout_ms < 0
                or busy_timeout_ms > _MAX_BUSY_TIMEOUT_MS
            ):
                raise ValueError(
                    "busy_timeout_ms 必须是 0 到 2^31-1 的整数或 None"
                )
        self._busy_timeout_ms = busy_timeout_ms
        self._clock = clock if clock is not None else _utc_now_text
        if not callable(self._clock):
            raise TypeError("clock 必须是返回 UTC 时间字符串的可调用对象")
        if not self._path.parent.is_dir():
            raise FileNotFoundError(
                f"续测 SQLite 库必须位于已存在的运行容器目录: {self._path.parent}"
            )
        self._resolved_path: Path = self._path.resolve()
        self._identity: tuple[int, int] | None = None
        self._write_precheck_done = False

        if self._read_only:
            return

        # 写打开必须先只读预检版本与路径/文件指纹，先于任何 journal_mode/写连接。
        resolved, fingerprint, is_empty_branch = self._precheck_for_write(
            create_schema=create_schema
        )
        self._resolved_path = resolved
        self._assert_write_target_unchanged(
            resolved, fingerprint, is_empty_branch=is_empty_branch
        )

        if is_empty_branch:
            self._initialize_empty_database(resolved, fingerprint)
            self._write_precheck_done = True
            self._capture_identity(resolved)
            if self._journal_mode is not None:
                self._apply_journal_mode()
            with closing(self._open_rw_connection(resolved)) as connection:
                self._require_current_schema_version(connection)
                resume_schema.ensure_resume_schema(connection)
            return

        self._write_precheck_done = True
        self._capture_identity(resolved)
        if self._journal_mode is not None:
            self._apply_journal_mode()
        if create_schema:
            with self._transaction() as connection:
                resume_schema.create_resume_schema(connection)

    @staticmethod
    def _check_choice(value: str | None, allowed: frozenset[str], label: str) -> str | None:
        if value is None:
            return None
        normalized = value.upper()
        if normalized not in allowed:
            raise ValueError(f"{label} 必须是 {sorted(allowed)} 之一，收到 {value!r}")
        return normalized

    @property
    def database_path(self) -> Path:
        return self._path

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def available(self) -> bool:
        return self._path.is_file()

    @classmethod
    def for_production(
        cls,
        database_path: PathLike,
        *,
        read_only: bool = False,
        create_schema: bool = True,
        clock: Callable[[], str] | None = None,
    ) -> "SqliteResumeStore":
        """按 S1.3 探针证据选定的生产存储策略构造存档适配器。

        日志模式/同步级别/忙等待一律取自 :mod:`resume_storage_policy` 中被证据选定
        的生产策略，调用方不得在此处另选模式；无候选通过时 ``require_storage_profile``
        抛错并保持清晰失败状态，阻止据未定案参数进行生产发布。
        """
        from infrastructure.persistence import resume_storage_policy

        profile = resume_storage_policy.require_storage_profile()
        return cls(
            database_path,
            read_only=read_only,
            create_schema=create_schema,
            journal_mode=profile.journal_mode,
            synchronous=profile.synchronous,
            busy_timeout_ms=profile.busy_timeout_ms,
            clock=clock,
        )

    # ------------------------------------------------------------------
    # 连接、事务与完整性
    # ------------------------------------------------------------------

    @staticmethod
    def _stat_fingerprint(path: Path) -> tuple[int, int, int, int] | None:
        try:
            info = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return (
            int(info.st_dev),
            int(info.st_ino),
            int(info.st_size),
            int(info.st_mtime_ns),
        )

    def _capture_identity(self, resolved: Path) -> None:
        fingerprint = self._stat_fingerprint(resolved)
        self._identity = (
            None if fingerprint is None else (fingerprint[0], fingerprint[1])
        )

    def _assert_write_target_unchanged(
        self,
        resolved: Path,
        fingerprint: tuple[int, int, int, int] | None,
        *,
        is_empty_branch: bool,
    ) -> None:
        """复核 resolved 路径、非链接与文件身份指纹仍与预检一致。"""
        if self._path.is_symlink() or self._path.resolve() != resolved:
            raise resume_schema.ResumeSchemaError(
                "写打开目标路径在预检后发生变化或为符号链接",
                reason_code="path_identity_changed",
            )
        current = self._stat_fingerprint(resolved)
        if current != fingerprint:
            raise resume_schema.ResumeSchemaError(
                "写打开目标文件身份/指纹在预检后发生变化",
                reason_code="path_identity_changed",
            )
        if is_empty_branch and fingerprint is not None and current is not None:
            if current[2] != 0:
                raise resume_schema.ResumeSchemaError(
                    "空库分支目标文件大小已变化", reason_code="path_identity_changed"
                )

    @staticmethod
    def _open_ro_uri(path: Path) -> sqlite3.Connection:
        """以 ``mode=ro`` URI + ``query_only=ON`` 打开（仅只读 PRAGMA）。"""
        uri = f"{path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        return connection

    @staticmethod
    def _open_rw_connection(path: Path) -> sqlite3.Connection:
        uri = f"{path.resolve().as_uri()}?mode=rw"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _require_current_schema_version(connection: sqlite3.Connection) -> None:
        try:
            version = resume_schema.detect_schema_version(connection)
        except sqlite3.Error as error:
            raise resume_schema.ResumeSchemaError(
                f"读取续测 SQLite schema 版本失败: {error}",
                reason_code="version_unsupported",
            ) from error
        if version is None or not version.strip():
            raise resume_schema.ResumeSchemaError(
                "schema_version_missing: 续测 SQLite 库缺少有效 schema 版本",
                reason_code="schema_version_missing",
            )
        if version != resume_schema.RESUME_SCHEMA_VERSION:
            raise resume_schema.ResumeSchemaError(
                f"version_unsupported: 续测 SQLite schema 版本不受支持: {version!r}，"
                f"期望 {resume_schema.RESUME_SCHEMA_VERSION}",
                reason_code="version_unsupported",
            )

    def _precheck_for_write(
        self, *, create_schema: bool
    ) -> tuple[Path, tuple[int, int, int, int] | None, bool]:
        """写打开只读预检；先于任何写连接/journal_mode/DDL。

        返回 ``(resolved, fingerprint, is_empty_branch)``。拒绝时不创建/改写目标文件，
        不切日志模式，主库与既有 WAL 字节保持不变。
        """
        if self._path.is_symlink():
            raise resume_schema.ResumeSchemaError(
                f"写打开拒绝符号链接路径: {self._path}",
                reason_code="path_identity_changed",
            )
        resolved = self._path.resolve()
        fingerprint = self._stat_fingerprint(resolved)

        if fingerprint is None:
            if not create_schema:
                raise ResumeStoreError(
                    f"续测 SQLite 库不存在且 create_schema=False: {resolved}",
                    operation="precheck_write",
                    reason_code="store_not_found",
                )
            return resolved, None, True

        if fingerprint[2] == 0:
            # 已存在 0 字节文件：须 create_schema=True 且 mode=ro 核实无用户表。
            if not create_schema:
                raise resume_schema.ResumeSchemaError(
                    "0 字节续测库文件无 schema 版本且 create_schema=False",
                    reason_code="schema_version_missing",
                )
            try:
                with closing(self._open_ro_uri(resolved)) as connection:
                    user_tables = self._user_tables(connection)
            except sqlite3.Error as error:
                raise resume_schema.ResumeSchemaError(
                    f"0 字节续测库只读预检失败: {error}",
                    reason_code="schema_version_missing",
                ) from error
            if user_tables:
                raise resume_schema.ResumeSchemaError(
                    "非空续测库缺少有效 schema 版本",
                    reason_code="schema_version_missing",
                )
            self._assert_write_target_unchanged(
                resolved, fingerprint, is_empty_branch=True
            )
            return resolved, fingerprint, True

        # 分支 B：已存在非空库，严格在 mode=ro + query_only=ON 下读版本。
        try:
            with closing(self._open_ro_uri(resolved)) as connection:
                version = resume_schema.detect_schema_version(connection)
        except sqlite3.Error as error:
            raise resume_schema.ResumeSchemaError(
                f"续测 SQLite 库文件损坏或不是有效 SQLite 数据库: {error}",
                reason_code="version_unsupported",
            ) from error
        if version is None or not version.strip():
            raise resume_schema.ResumeSchemaError(
                "schema_version_missing: 非空续测库缺少 schema 版本元数据或版本空白",
                reason_code="schema_version_missing",
            )
        if version != resume_schema.RESUME_SCHEMA_VERSION:
            raise resume_schema.ResumeSchemaError(
                f"version_unsupported: 续测 SQLite schema 版本不受支持: {version!r}，"
                f"期望 {resume_schema.RESUME_SCHEMA_VERSION}",
                reason_code="version_unsupported",
            )
        self._assert_write_target_unchanged(
            resolved, fingerprint, is_empty_branch=False
        )
        return resolved, fingerprint, False

    @staticmethod
    def _user_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
        rows = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def _initialize_empty_database(
        self,
        resolved: Path,
        fingerprint: tuple[int, int, int, int] | None,
    ) -> None:
        """空库受控初始化：事务内复查仍空再建当前定版 schema。"""
        self._assert_write_target_unchanged(
            resolved, fingerprint, is_empty_branch=True
        )
        if fingerprint is None:
            uri = f"{resolved.as_uri()}?mode=rwc"
        else:
            uri = f"{resolved.as_uri()}?mode=rw"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            if self._busy_timeout_ms is not None:
                connection.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                if self._user_tables(connection):
                    raise resume_schema.ResumeSchemaError(
                        "初始化空库事务内发现已有用户表，拒绝覆盖",
                        reason_code="version_unsupported",
                    )
                if resume_schema.detect_schema_version(connection) is not None:
                    raise resume_schema.ResumeSchemaError(
                        "初始化空库事务内发现已有版本登记，拒绝覆盖",
                        reason_code="version_unsupported",
                    )
                resume_schema.create_resume_schema(connection)
        finally:
            connection.close()

    def _assert_transaction_identity(self, resolved: Path) -> None:
        if self._path.is_symlink() or self._path.resolve() != resolved:
            raise resume_schema.ResumeSchemaError(
                "写事务目标路径已变化", reason_code="path_identity_changed"
            )
        fingerprint = self._stat_fingerprint(resolved)
        if fingerprint is None:
            raise resume_schema.ResumeSchemaError(
                "写事务目标库文件不存在", reason_code="path_identity_changed"
            )
        if self._identity is not None and (fingerprint[0], fingerprint[1]) != self._identity:
            raise resume_schema.ResumeSchemaError(
                "写事务目标库 inode 身份已变化", reason_code="path_identity_changed"
            )

    def _apply_journal_mode(self) -> None:
        resolved = self._resolved_path
        self._assert_transaction_identity(resolved)
        with closing(self._open_rw_connection(resolved)) as connection:
            connection.execute(f"PRAGMA journal_mode = {self._journal_mode}").fetchone()

    def _connect(self, *, write: bool) -> sqlite3.Connection:
        if write:
            self._ensure_writable()
            return self._open_rw_connection(self._resolved_path)
        # S1.4a ④ / S1.4c ①：所有只读查询连接统一真 mode=ro URI + query_only=ON，
        # 仅设只读安全 PRAGMA（foreign_keys 与可选非负 busy_timeout），不切日志/同步模式、
        # 不建表、不靠 keeper，关闭时不做最后连接 checkpoint、不删/改主库或既有 WAL。
        uri = f"{self._path.resolve().as_uri()}?mode=ro"
        timeout_seconds = (
            float(self._busy_timeout_ms) / 1000.0
            if self._busy_timeout_ms is not None
            else 5.0
        )
        connection = sqlite3.connect(
            uri, uri=True, isolation_level=None, timeout=timeout_seconds
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA foreign_keys = ON")
            if self._busy_timeout_ms is not None:
                connection.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    @staticmethod
    def _read_sqlite_error(error: sqlite3.Error) -> ResumeStoreError:
        text = str(error)
        lowered = text.lower()
        if isinstance(error, sqlite3.DatabaseError) and (
            "not a database" in lowered
            or "malformed" in lowered
            or "corrupt" in lowered
            or "disk image" in lowered
        ):
            return ResumeStoreCorruptionError(
                f"续测 SQLite 库文件损坏: {text}",
                reason_code="store_corrupt",
            )
        return ResumeStoreError(
            f"续测 SQLite 只读读取失败: {text}",
            reason_code="store_read_error",
        )

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection]:
        if not self._path.is_file():
            raise ResumeStoreError(
                "续测 SQLite 库不存在", reason_code="store_not_found"
            )
        try:
            connection = self._connect(write=False)
        except sqlite3.Error as error:
            raise self._read_sqlite_error(error) from error
        try:
            try:
                resume_schema.ensure_read_compatible_resume_schema(connection)
            except resume_schema.ResumeSchemaError as error:
                raise ResumeStoreError(
                    str(error),
                    reason_code=error.reason_code or "schema_version_unsupported",
                ) from error
            except sqlite3.Error as error:
                raise self._read_sqlite_error(error) from error
            try:
                yield connection
            except sqlite3.Error as error:
                raise self._read_sqlite_error(error) from error
            except (ResumeContractError, TypeError, ValueError, KeyError, OverflowError) as error:
                raise ResumeStoreCorruptionError(
                    f"续测 SQLite 行数据无法构造有效领域事实: {error}",
                    reason_code="store_corrupt",
                ) from error
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._ensure_writable()
        connection: sqlite3.Connection | None = None
        try:
            resolved = self._resolved_path
            # 1) mode=ro 预检版本与文件身份（先于 mode=rw 写连接与 synchronous）。
            self._assert_transaction_identity(resolved)
            with closing(self._open_ro_uri(resolved)) as ro_connection:
                self._require_current_schema_version(ro_connection)
            self._assert_transaction_identity(resolved)

            # 2) 仅打开同一 resolved 路径的 mode=rw 写连接，事务外先复核版本再设 synchronous。
            connection = self._connect(write=True)
            self._require_current_schema_version(connection)
            connection.execute("PRAGMA foreign_keys = ON")
            if self._busy_timeout_ms is not None:
                connection.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
            if self._synchronous is not None:
                connection.execute(f"PRAGMA synchronous = {self._synchronous}")
            connection.execute("BEGIN IMMEDIATE")
            # 3) BEGIN IMMEDIATE 后、任何 DDL/业务 DML 或 yield 前再次复核版本；不符回滚。
            with connection:
                self._require_current_schema_version(connection)
                yield connection
        except sqlite3.Error as error:
            raise ResumeStoreError(
                f"续测 SQLite 写事务失败: {error}",
                reason_code="store_write_error",
                operation="sqlite_transaction",
            ) from error
        except (ResumeContractError, TypeError, ValueError, KeyError, OverflowError) as error:
            raise ResumeStoreCorruptionError(
                f"续测 SQLite 写事务读取到非法领域事实: {error}",
                reason_code="store_corrupt",
            ) from error
        finally:
            if connection is not None:
                connection.close()

    def _ensure_writable(self) -> None:
        if self._read_only:
            raise ResumeStoreError(
                "只读续测库存档不允许写入", reason_code="read_only_store"
            )

    def _require_measuring(
        self,
        task: Any,
        *,
        stage_task_id: str,
        operation: str,
    ) -> None:
        """发布/交付后的测量资格写操作必须被拒绝，且不自动重开任务。"""
        if TaskDeliveryStatus(task["delivery_status"]) is not TaskDeliveryStatus.MEASURING:
            raise ResumeStoreError(
                "阶段任务不在 MEASURING 状态，拒绝改变测量资格的写入",
                stage_task_id=stage_task_id,
                operation=operation,
            )

    @staticmethod
    def _has_armed_column(connection: sqlite3.Connection) -> bool:
        """旧档可能缺少 ``armed`` 列；读取/写入时按列存在性兼容，绝不 ALTER 旧档结构。"""
        rows = connection.execute("PRAGMA table_info(protection_states)").fetchall()
        return any(str(item[1]) == "armed" for item in rows)

    @staticmethod
    def _quick_check(connection: sqlite3.Connection) -> None:
        rows = connection.execute("PRAGMA quick_check").fetchall()
        messages = [str(row[0]) for row in rows]
        if messages != ["ok"]:
            raise ResumeStoreCorruptionError(
                "续测 SQLite 库结构校验失败: " + "; ".join(messages),
                reason_code="store_corrupt",
            )

    @staticmethod
    def _ensure_frozen_documents(document_rows: Any) -> None:
        for row in document_rows:
            body = row["body"]
            if not isinstance(body, (bytes, bytearray)):
                raise ResumeStoreCorruptionError("冻结正文不是二进制数据")
            body_bytes = bytes(body)
            if len(body_bytes) != int(row["byte_size"]):
                raise ResumeStoreCorruptionError(
                    f"冻结正文 {row['kind']} 字节数不一致: {len(body_bytes)} != {row['byte_size']}"
                )
            if sha256_bytes(body_bytes) != str(row["sha256"]):
                raise ResumeStoreCorruptionError(
                    f"冻结正文 {row['kind']} 的 SHA-256 校验失败"
                )

    def _ensure_integrity(
        self,
        connection: sqlite3.Connection,
        *,
        stage_task_id: str | None = None,
        structural: bool = False,
    ) -> None:
        """校验 schema 与冻结正文摘要。

        ``stage_task_id`` 显式给出时只校验目标阶段行（阶段写事务的隔离边界）；
        只有全库显式校验入口（``verify_integrity``）才允许省略并检查全部阶段。
        """
        try:
            resume_schema.ensure_resume_schema(connection)
        except resume_schema.ResumeSchemaError as error:
            raise ResumeStoreError(str(error), operation="verify_schema") from error
        if structural:
            self._quick_check(connection)
        if stage_task_id is None:
            rows = connection.execute(
                "SELECT stage_task_id, kind, sha256, byte_size, body FROM frozen_documents"
            ).fetchall()
        else:
            parse_stage_task_id(stage_task_id)
            rows = connection.execute(
                """
                SELECT stage_task_id, kind, sha256, byte_size, body
                FROM frozen_documents WHERE stage_task_id = ?
                """,
                (stage_task_id,),
            ).fetchall()
        self._ensure_frozen_documents(rows)

    def verify_integrity(self) -> None:
        """只读校验全库结构与冻结正文摘要；``"1"`` 只读兼容，失败即拒绝继续/写入。"""
        with self._read_connection() as connection:
            if self._read_only:
                try:
                    resume_schema.ensure_read_compatible_resume_schema(connection)
                except resume_schema.ResumeSchemaError as error:
                    raise ResumeStoreError(
                        str(error), reason_code=error.reason_code
                    ) from error
                self._quick_check(connection)
                rows = connection.execute(
                    "SELECT stage_task_id, kind, sha256, byte_size, body FROM frozen_documents"
                ).fetchall()
                self._ensure_frozen_documents(rows)
                return
            self._ensure_integrity(connection, structural=True)

    def _require_task(self, connection: sqlite3.Connection, stage_task_id: str):
        parse_stage_task_id(stage_task_id)
        row = connection.execute(
            "SELECT * FROM stage_tasks WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchone()
        if row is None:
            raise ResumeStoreError(
                f"阶段任务不存在: {stage_task_id}",
                stage_task_id=stage_task_id,
                reason_code="stage_task_not_found",
            )
        return row

    def _tombstone_exists(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> bool:
        tables = self._user_tables(connection)
        if resume_schema.RETIRED_STAGE_TASKS_TABLE not in tables:
            return False
        row = connection.execute(
            f"SELECT 1 FROM {resume_schema.RETIRED_STAGE_TASKS_TABLE} "
            "WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchone()
        return row is not None

    def _active_stage_task_or_raise(
        self, connection: sqlite3.Connection, stage_task_id: str, *, operation: str
    ):
        """先核墓碑再核目标行存在；绝不把已删 ``stage_task_id`` 写回 ``stage_tasks``。"""
        parse_stage_task_id(stage_task_id)
        if self._tombstone_exists(connection, stage_task_id):
            raise ResumeStoreError(
                f"阶段任务已删除/存在墓碑，拒绝正式发布: {stage_task_id}",
                stage_task_id=stage_task_id,
                operation=operation,
                reason_code="stage_task_retired",
            )
        return self._require_task(connection, stage_task_id)

    # ------------------------------------------------------------------
    # 创建与冻结正文
    # ------------------------------------------------------------------

    def create_task(self, request: CreateResumeTaskRequest) -> ResumeTaskDetail:
        self._ensure_writable()
        if not isinstance(request, CreateResumeTaskRequest):
            raise TypeError("request 必须是 CreateResumeTaskRequest")
        identity = request.identity
        grid = request.grid
        with self._transaction() as connection:
            self._ensure_integrity(
                connection, stage_task_id=identity.stage_task_id, structural=True
            )
            retired = connection.execute(
                f"SELECT 1 FROM {resume_schema.RETIRED_STAGE_TASKS_TABLE} "
                "WHERE stage_task_id = ?",
                (identity.stage_task_id,),
            ).fetchone()
            if retired is not None:
                raise ResumeStoreError(
                    f"阶段任务身份已删除并受墓碑保护，不得复用: {identity.stage_task_id}",
                    stage_task_id=identity.stage_task_id,
                    operation="create_task",
                    reason_code="stage_task_id_retired",
                )
            existing = connection.execute(
                "SELECT 1 FROM stage_tasks WHERE stage_task_id = ?",
                (identity.stage_task_id,),
            ).fetchone()
            if existing is not None:
                raise ResumeStoreError(
                    f"阶段任务已存在，不能重复创建: {identity.stage_task_id}",
                    stage_task_id=identity.stage_task_id,
                    operation="create_task",
                )
            connection.execute(
                """
                INSERT INTO stage_tasks (
                    stage_task_id, run_id, stage, created_at, measurement_type,
                    formal_result_schema_version, formal_result_status,
                    delivery_status, delivery_reason, display_name,
                    planned_frequencies_json, planned_paths_json,
                    planned_target_inputs_json, planned_power_points_json,
                    planned_points_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    identity.stage_task_id,
                    identity.run_id,
                    identity.stage,
                    request.created_at,
                    identity.measurement_type,
                    identity.formal_result_schema_version,
                    FORMAL_RESULT_STATUS_COMPLETED,
                    INITIAL_TASK_DELIVERY_STATUS.value,
                    _json_text(list(grid.frequencies)),
                    _json_text(list(grid.paths)),
                    _json_text(list(grid.target_inputs_dbm)),
                    _json_text(list(grid.power_points_dbm)),
                    grid.planned_points_total,
                ),
            )
            for document in request.frozen_documents:
                self._insert_frozen_document(
                    connection, document, created_at=request.created_at
                )
            connection.execute(
                """
                INSERT INTO progress_snapshots (
                    stage_task_id, scan_round, planned_points_total,
                    committed_valid_points, last_scan_round, last_frequency_ghz,
                    last_path, last_target_input_dbm, last_power_dbm,
                    last_valid_points, updated_at
                ) VALUES (?, 1, ?, 0, NULL, NULL, NULL, NULL, NULL, NULL, ?)
                """,
                (
                    identity.stage_task_id,
                    grid.planned_points_total,
                    request.created_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO completion_markers (
                    stage_task_id, scan_round, completed_paths_json,
                    completed_path_frequencies_json, completed_frequencies_json,
                    completed_target_points_json, updated_at
                ) VALUES (?, 1, '[]', '[]', '[]', '[]', ?)
                """,
                (identity.stage_task_id, request.created_at),
            )
            if identity.stage == STAGE_AMPLIFIER and self._has_armed_column(connection):
                # 显式持久化“保护已知未触发”事实（triggered=0, armed=0）：保护适用的
                # 主功放任务缺少该行时一律视为保护状态未确认（旧档只读 fail-closed）。
                # 旧 schema 无 ``armed`` 列时不写这一行：该库无法表达 armed，读取保护行
                # 一律按不可确认处理，安全门从入口即拒绝，亦不回填旧库。
                connection.execute(
                    """
                    INSERT INTO protection_states (
                        stage_task_id, triggered, active, operator_cleared,
                        trigger_reason, triggered_round, triggered_point_json,
                        cleared_at, armed, updated_at
                    ) VALUES (?, 0, 0, 0, NULL, NULL, NULL, NULL, 0, ?)
                    """,
                    (identity.stage_task_id, request.created_at),
                )
        return self.load_task(identity.stage_task_id)

    def _insert_frozen_document(
        self,
        connection: sqlite3.Connection,
        document: FrozenDocument,
        *,
        created_at: str,
    ) -> None:
        body = document.body
        if not isinstance(body, bytes):
            raise ResumeStoreError("冻结正文必须是 bytes")
        connection.execute(
            """
            INSERT INTO frozen_documents (
                stage_task_id, kind, schema_version, sha256, byte_size,
                source_path, body, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document.stage_task_id,
                document.kind.value,
                document.schema_version,
                sha256_bytes(body),
                len(body),
                document.source_path,
                body,
                created_at,
            ),
        )

    # ------------------------------------------------------------------
    # 逐点事务
    # ------------------------------------------------------------------

    def commit_point(
        self,
        stage_task_id: str,
        point: CommittedPoint,
        *,
        markers: CompletionMarkers,
        scan_round: ScanRound,
    ) -> PointCommitResult:
        self._ensure_writable()
        if not isinstance(point, CommittedPoint):
            raise TypeError("point 必须是 CommittedPoint")
        if not isinstance(markers, CompletionMarkers):
            raise TypeError("markers 必须是 CompletionMarkers")
        if not isinstance(scan_round, ScanRound):
            raise TypeError("scan_round 必须是 ScanRound")
        parse_stage_task_id(stage_task_id)
        is_amplifier = parse_stage_task_id(stage_task_id)[1] == STAGE_AMPLIFIER
        if point.point.stage_task_id != stage_task_id:
            raise ResumeStoreError("点不属于目标阶段任务", stage_task_id=stage_task_id)
        if markers.stage_task_id != stage_task_id:
            raise ResumeStoreError("完成标记不属于目标阶段任务", stage_task_id=stage_task_id)
        if scan_round.stage_task_id != stage_task_id:
            raise ResumeStoreError("扫描轮次不属于目标阶段任务", stage_task_id=stage_task_id)
        if point.point.scan_round != scan_round.scan_round:
            raise ResumeStoreError("点身份与扫描轮次不一致", stage_task_id=stage_task_id)
        if markers.scan_round != scan_round.scan_round:
            raise ResumeStoreError("完成标记与扫描轮次不一致", stage_task_id=stage_task_id)

        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id)
            task = self._require_task(connection, stage_task_id)
            self._require_measuring(
                task, stage_task_id=stage_task_id, operation="commit_point"
            )
            if point.point.measurement_type != task["measurement_type"]:
                raise ResumeStoreError(
                    "点身份 measurement_type 与阶段任务不一致",
                    stage_task_id=stage_task_id,
                )
            protection = (
                self._read_protection(connection, stage_task_id)
                if is_amplifier
                else None
            )
            if protection is not None and protection.blocks_resume:
                raise ResumeStoreError(
                    "保护未由操作者清除，禁止提交主功放测量点",
                    stage_task_id=stage_task_id,
                    operation="commit_point",
                    reason_code="protection_active",
                )
            if is_amplifier and scan_round.status is not ScanRoundStatus.IN_PROGRESS and scan_round.status is not ScanRoundStatus.COMPLETED:
                raise ResumeStoreError(
                    "主功放点只能提交到进行中或正常闭合轮次",
                    stage_task_id=stage_task_id,
                    operation="commit_point",
                )
            grid = self._grid_from_stage_row(task)
            if not grid.contains_point(point.point):
                raise ResumeStoreError(
                    "点坐标不在冻结计划网格内",
                    stage_task_id=stage_task_id,
                    operation="commit_point",
                )
            if point.valid and point.complete:
                # 有效且完整点必须在本事务写入非空、可解析且含本点实测值的正文；
                # 空映射/仅缺失值不得计入进度，也不得为后续完成守卫留下假证据。
                if not point.has_measured_values:
                    raise ResumeStoreError(
                        "有效且完整点的正文必须非空且包含本点实测值",
                        stage_task_id=stage_task_id,
                        operation="commit_point",
                    )
                try:
                    _json_text(dict(point.values))
                except (TypeError, ValueError) as error:
                    raise ResumeStoreError(
                        "有效且完整点的正文无法序列化为可解析 JSON",
                        stage_task_id=stage_task_id,
                        operation="commit_point",
                    ) from error
                if str(task["stage"]) == STAGE_DRIVER_MAPPING:
                    try:
                        _validate_driver_point_body(point.point, dict(point.values))
                    except ResumeStoreError as error:
                        raise ResumeStoreError(
                            str(error),
                            stage_task_id=stage_task_id,
                            operation="commit_point",
                        ) from error
            progress_row = connection.execute(
                "SELECT * FROM progress_snapshots WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchone()
            if progress_row is None:
                raise ResumeStoreError("阶段任务缺少进度行", stage_task_id=stage_task_id)
            planned = grid.planned_points_total
            if int(progress_row["planned_points_total"]) != planned:
                raise ResumeStoreCorruptionError(
                    "进度计划总数与冻结网格不一致", stage_task_id=stage_task_id
                )
            current_round = int(progress_row["scan_round"])
            if scan_round.scan_round < current_round:
                raise ResumeStoreError(
                    "旧扫描轮次只读可查看，不允许原地改写",
                    stage_task_id=stage_task_id,
                )
            closed_round = connection.execute(
                "SELECT status FROM scan_rounds WHERE stage_task_id = ? AND scan_round = ?",
                (stage_task_id, scan_round.scan_round),
            ).fetchone()
            if (
                str(task["stage"]) == STAGE_DRIVER_MAPPING
                and closed_round is not None
                and closed_round["status"] != ScanRoundStatus.IN_PROGRESS.value
            ):
                raise ResumeStoreError(
                    "已结束扫描轮次只读可查看，不允许写入点事实",
                    stage_task_id=stage_task_id,
                    operation="commit_point",
                )
            skip_closed_duplicate = False
            if (
                is_amplifier
                and closed_round is not None
                and closed_round["status"] != ScanRoundStatus.IN_PROGRESS.value
            ):
                if not self._point_is_counted_duplicate(connection, point):
                    raise ResumeStoreError(
                        "已结束扫描轮次只读可查看，不允许写入点事实",
                        stage_task_id=stage_task_id,
                        operation="commit_point",
                    )
                skip_closed_duplicate = True
            if skip_closed_duplicate:
                write_result = "duplicate"
            else:
                self._upsert_scan_round(
                    connection, scan_round, operation="commit_point"
                )
                write_result = self._write_point_row(connection, point)
            if int(progress_row["scan_round"]) == scan_round.scan_round:
                count = int(progress_row["committed_valid_points"])
            else:
                count = 0
            if write_result != "duplicate" and point.is_counted_valid_point:
                count += 1
            if count > planned:
                raise ResumeStoreError(
                    "已计入有效点超过冻结网格计划总数",
                    stage_task_id=stage_task_id,
                    operation="commit_point",
                )
            if not skip_closed_duplicate:
                self._upsert_markers(connection, markers)
            if write_result != "duplicate" and point.is_valid_measured_point:
                # raw 也可成为最后成功位置；计数仍只增加 target 有效点。
                last_point = point.point
            elif current_round == scan_round.scan_round and progress_row["last_scan_round"] is not None:
                last_point = self._point_from_progress(task, progress_row)
            else:
                last_point = None
            if is_amplifier:
                count, valid_frequencies = self._amplifier_union_progress(
                    connection, task, stage_task_id=stage_task_id, grid=grid
                )
            self._write_progress(
                connection,
                stage_task_id=stage_task_id,
                scan_round=scan_round.scan_round,
                planned_points_total=planned,
                committed_valid_points=count,
                last_point=last_point,
                updated_at=self._clock(),
            )
            if is_amplifier:
                progress = self._read_progress(
                    connection,
                    stage_task_id,
                    task,
                    _union_progress=(count, valid_frequencies),
                )
                last_committed = progress.last_committed or RecoveryPosition(
                    stage_task_id=stage_task_id,
                    scan_round=scan_round.scan_round,
                    point=None,
                    valid_points=progress.committed_valid_points,
                )
                return PointCommitResult(
                    stage_task_id=stage_task_id,
                    accepted=write_result != "duplicate",
                    idempotent_duplicate=write_result == "duplicate",
                    last_committed=last_committed,
                    progress=progress,
                )
            valid_frequencies = self._valid_frequencies_for_round(
                connection,
                task,
                stage_task_id=stage_task_id,
                scan_round=scan_round.scan_round,
            )
        progress = ProgressSnapshot(
            stage_task_id=stage_task_id,
            scan_round=scan_round.scan_round,
            planned_points_total=planned,
            committed_valid_points=count,
            markers=markers,
            last_committed=(
                None
                if last_point is None
                else RecoveryPosition(
                    stage_task_id=stage_task_id,
                    scan_round=last_point.scan_round,
                    point=last_point,
                    valid_points=count,
                )
            ),
            valid_frequencies=valid_frequencies,
        )
        return PointCommitResult(
            stage_task_id=stage_task_id,
            accepted=write_result != "duplicate",
            idempotent_duplicate=write_result == "duplicate",
            last_committed=RecoveryPosition(
                stage_task_id=stage_task_id,
                scan_round=last_point.scan_round if last_point is not None else scan_round.scan_round,
                point=last_point,
                valid_points=count,
            ),
            progress=progress,
        )

    def _write_point_row(
        self, connection: sqlite3.Connection, point: CommittedPoint
    ) -> str:
        """写入逻辑点，返回 ``inserted``/``updated``/``duplicate``。

        已计入进度的点重试必须幂等：不重复计数、不覆盖已确认值。首次未计入
        （无效/不完整）的点在同一逻辑身份重试时允许以新结果替换一次，成功后计入。
        """
        identity = point.point
        path_key = identity.path or ""
        target_key = _number_key(identity.target_input_dbm)
        power_key = _number_key(identity.power_dbm)
        source_key = _number_key(identity.source_power_dbm)
        existing = connection.execute(
            """
            SELECT valid, complete FROM points
            WHERE stage_task_id = ? AND scan_round = ? AND frequency_ghz = ?
              AND path_key = ? AND target_key = ? AND power_key = ?
              AND point_kind = ? AND source_key = ?
            """,
            (
                identity.stage_task_id,
                identity.scan_round,
                identity.frequency_ghz,
                path_key,
                target_key,
                power_key,
                identity.kind,
                source_key,
            ),
        ).fetchone()
        if existing is None:
            connection.execute(
                """
                INSERT INTO points (
                    stage_task_id, scan_round, measurement_type, point_kind,
                    frequency_ghz, path, target_input_dbm, power_dbm,
                    source_power_dbm, path_key, target_key, power_key, source_key,
                    valid, complete, values_json, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identity.stage_task_id,
                    identity.scan_round,
                    identity.measurement_type,
                    identity.kind,
                    identity.frequency_ghz,
                    identity.path,
                    identity.target_input_dbm,
                    identity.power_dbm,
                    identity.source_power_dbm,
                    path_key,
                    target_key,
                    power_key,
                    source_key,
                    1 if point.valid else 0,
                    1 if point.complete else 0,
                    _json_text(dict(point.values)),
                    self._clock(),
                ),
            )
            return "inserted"
        if bool(existing["valid"]) and bool(existing["complete"]):
            return "duplicate"
        connection.execute(
            """
            UPDATE points SET measurement_type = ?, frequency_ghz = ?, path = ?,
                target_input_dbm = ?, power_dbm = ?, source_power_dbm = ?,
                path_key = ?, target_key = ?, power_key = ?, source_key = ?,
                valid = ?, complete = ?, values_json = ?, committed_at = ?
            WHERE stage_task_id = ? AND scan_round = ? AND frequency_ghz = ?
              AND path_key = ? AND target_key = ? AND power_key = ?
              AND point_kind = ? AND source_key = ?
            """,
            (
                identity.measurement_type,
                identity.frequency_ghz,
                identity.path,
                identity.target_input_dbm,
                identity.power_dbm,
                identity.source_power_dbm,
                path_key,
                target_key,
                power_key,
                source_key,
                1 if point.valid else 0,
                1 if point.complete else 0,
                _json_text(dict(point.values)),
                self._clock(),
                identity.stage_task_id,
                identity.scan_round,
                identity.frequency_ghz,
                path_key,
                target_key,
                power_key,
                identity.kind,
                source_key,
            ),
        )
        return "updated"

    def _upsert_markers(
        self, connection: sqlite3.Connection, markers: CompletionMarkers
    ) -> None:
        connection.execute(
            """
            INSERT INTO completion_markers (
                stage_task_id, scan_round, completed_paths_json,
                completed_path_frequencies_json, completed_frequencies_json,
                completed_target_points_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (stage_task_id, scan_round) DO UPDATE SET
                completed_paths_json = excluded.completed_paths_json,
                completed_path_frequencies_json =
                    excluded.completed_path_frequencies_json,
                completed_frequencies_json = excluded.completed_frequencies_json,
                completed_target_points_json = excluded.completed_target_points_json,
                updated_at = excluded.updated_at
            """,
            (
                markers.stage_task_id,
                markers.scan_round,
                _json_text(list(markers.completed_paths)),
                _json_text([list(item) for item in markers.completed_path_frequencies]),
                _json_text(list(markers.completed_frequencies)),
                _json_text([list(item) for item in markers.completed_target_points]),
                self._clock(),
            ),
        )

    def _write_progress(
        self,
        connection: sqlite3.Connection,
        *,
        stage_task_id: str,
        scan_round: int,
        planned_points_total: int,
        committed_valid_points: int,
        last_point: LogicalPointIdentity | None,
        updated_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO progress_snapshots (
                stage_task_id, scan_round, planned_points_total,
                committed_valid_points, last_scan_round, last_frequency_ghz,
                last_point_kind, last_path, last_target_input_dbm,
                last_power_dbm, last_source_power_dbm, last_valid_points,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (stage_task_id) DO UPDATE SET
                scan_round = excluded.scan_round,
                planned_points_total = excluded.planned_points_total,
                committed_valid_points = excluded.committed_valid_points,
                last_scan_round = excluded.last_scan_round,
                last_frequency_ghz = excluded.last_frequency_ghz,
                last_point_kind = excluded.last_point_kind,
                last_path = excluded.last_path,
                last_target_input_dbm = excluded.last_target_input_dbm,
                last_power_dbm = excluded.last_power_dbm,
                last_source_power_dbm = excluded.last_source_power_dbm,
                last_valid_points = excluded.last_valid_points,
                updated_at = excluded.updated_at
            """,
            (
                stage_task_id,
                scan_round,
                planned_points_total,
                committed_valid_points,
                None if last_point is None else last_point.scan_round,
                None if last_point is None else last_point.frequency_ghz,
                None if last_point is None else last_point.kind,
                None if last_point is None else last_point.path,
                None if last_point is None else last_point.target_input_dbm,
                None if last_point is None else last_point.power_dbm,
                None if last_point is None else last_point.source_power_dbm,
                None if last_point is None else committed_valid_points,
                updated_at,
            ),
        )

    @staticmethod
    def _point_is_counted_duplicate(
        connection: sqlite3.Connection, point: CommittedPoint
    ) -> bool:
        identity = point.point
        row = connection.execute(
            """
            SELECT valid, complete FROM points
            WHERE stage_task_id = ? AND scan_round = ? AND frequency_ghz = ?
              AND path_key = ? AND target_key = ? AND power_key = ?
              AND point_kind = ? AND source_key = ?
            """,
            (
                identity.stage_task_id,
                identity.scan_round,
                identity.frequency_ghz,
                identity.path or "",
                _number_key(identity.target_input_dbm),
                _number_key(identity.power_dbm),
                identity.kind,
                _number_key(identity.source_power_dbm),
            ),
        ).fetchone()
        return row is not None and bool(row["valid"]) and bool(row["complete"])

    def _markers_by_round(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> dict[int, CompletionMarkers]:
        rows = connection.execute(
            "SELECT * FROM completion_markers WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchall()
        return {
            int(row["scan_round"]): self._markers_from_row(
                stage_task_id, int(row["scan_round"]), row
            )
            for row in rows
        }

    @staticmethod
    def _persisted_amplifier_points(
        connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[CommittedPoint, ...] | None:
        """从库内点行独立重建主功放已提交点；损坏或非对象正文立即拒判。"""
        rows = connection.execute(
            """
            SELECT * FROM points
            WHERE stage_task_id = ? AND valid = 1 AND complete = 1
            ORDER BY scan_round, frequency_ghz, power_key, point_kind
            """,
            (stage_task_id,),
        ).fetchall()
        points: list[CommittedPoint] = []
        for row in rows:
            if not _stored_values_have_measured_value(row["values_json"]):
                return None
            try:
                values = _json_value(row["values_json"])
                if not isinstance(values, dict):
                    return None
                identity = LogicalPointIdentity(
                    stage_task_id=stage_task_id,
                    measurement_type=str(row["measurement_type"]),
                    scan_round=int(row["scan_round"]),
                    frequency_ghz=_coerce_float(row["frequency_ghz"], "frequency_ghz"),
                    path=row["path"],
                    target_input_dbm=(
                        None
                        if row["target_input_dbm"] is None
                        else _coerce_float(row["target_input_dbm"], "target_input_dbm")
                    ),
                    power_dbm=(
                        None
                        if row["power_dbm"] is None
                        else _coerce_float(row["power_dbm"], "power_dbm")
                    ),
                    kind=str(row["point_kind"]),
                    source_power_dbm=(
                        None
                        if row["source_power_dbm"] is None
                        else _coerce_float(row["source_power_dbm"], "source_power_dbm")
                    ),
                )
                points.append(
                    CommittedPoint(
                        point=identity, values=values, valid=True, complete=True
                    )
                )
            except (
                ResumeContractError,
                ResumeStoreError,
                KeyError,
                TypeError,
                ValueError,
                OverflowError,
            ):
                return None
        return tuple(points)

    def _amplifier_union_progress(
        self,
        connection: sqlite3.Connection,
        task_row: Any,
        *,
        stage_task_id: str,
        grid: PlannedMeasurementGrid,
    ) -> tuple[int, tuple[float, ...]]:
        """轻量派生主功放进度并集与已闭合进度频点（与领域视图规则一致）。

        计数仅依赖点行坐标/标志与既有进度快照（同事务已保证单调不减），
        不逐点反序列化历史所有轮次的 ``values_json``；严格 canonical 正文与
        早停公式复核由 ``_persisted_measurement_complete`` / 正式选轮把关。
        """
        rounds = self._read_rounds(connection, stage_task_id)
        markers_by_round = self._markers_by_round(connection, stage_task_id)
        rows = connection.execute(
            """
            SELECT DISTINCT scan_round, frequency_ghz
            FROM points
            WHERE stage_task_id = ? AND point_kind = ? AND valid = 1 AND complete = 1
            """,
            (stage_task_id, POINT_KIND_TARGET),
        ).fetchall()
        freq_lookup = {round(float(f), 9): float(f) for f in grid.frequencies}
        power_lookup = {round(float(p), 9): float(p) for p in grid.power_points_dbm}
        max_round_by_freq: dict[float, int] = {}
        for r in rows:
            raw_freq = float(r["frequency_ghz"])
            freq_val = freq_lookup.get(round(raw_freq, 9))
            if freq_val is None:
                freq_val = next(
                    (f for f in grid.frequencies if abs(float(f) - raw_freq) <= 1e-9),
                    None,
                )
            if freq_val is None:
                continue
            rn = int(r["scan_round"])
            if rn > max_round_by_freq.get(freq_val, 0):
                max_round_by_freq[freq_val] = rn

        round_map = {item.scan_round: item for item in rounds}
        latest_by_freq: dict[float, ScanRound] = {}
        for freq_val, max_rn in max_round_by_freq.items():
            rnd = round_map.get(max_rn)
            if rnd is not None:
                latest_by_freq[freq_val] = rnd

        candidate_rounds = sorted({rnd.scan_round for rnd in latest_by_freq.values()})
        valid_powers: dict[int, dict[float, set[float]]] = {}
        candidate_bodies: dict[int, dict[float, dict[float, dict[str, Any]]]] = {}
        if candidate_rounds:
            placeholders = ",".join("?" for _ in candidate_rounds)
            measured_rows = connection.execute(
                f"""
                SELECT scan_round, frequency_ghz, power_dbm, values_json
                FROM points
                WHERE stage_task_id = ? AND point_kind = ? AND valid = 1 AND complete = 1
                  AND scan_round IN ({placeholders})
                """,
                (stage_task_id, POINT_KIND_TARGET, *candidate_rounds),
            ).fetchall()
            for item in measured_rows:
                raw_body = item["values_json"]
                if not isinstance(raw_body, str) or raw_body in ("", "{}"):
                    continue
                try:
                    parsed = json.loads(raw_body)
                except (TypeError, ValueError):
                    continue
                if (
                    not isinstance(parsed, dict)
                    or not parsed
                    or not any(value is not None for value in parsed.values())
                ):
                    continue
                raw_power = float(item["power_dbm"])
                matched_power = power_lookup.get(round(raw_power, 9))
                if matched_power is None:
                    matched_power = next(
                        (p for p in grid.power_points_dbm if abs(p - raw_power) <= 1e-9),
                        None,
                    )
                if matched_power is None:
                    continue
                raw_freq = float(item["frequency_ghz"])
                matched_freq = freq_lookup.get(round(raw_freq, 9))
                if matched_freq is None:
                    matched_freq = next(
                        (f for f in grid.frequencies if abs(float(f) - raw_freq) <= 1e-9),
                        None,
                    )
                if matched_freq is None:
                    continue
                rnd_num = int(item["scan_round"])
                freq_val = float(matched_freq)
                valid_powers.setdefault(rnd_num, {}).setdefault(freq_val, set()).add(matched_power)
                candidate_bodies.setdefault(rnd_num, {}).setdefault(freq_val, {})[
                    matched_power
                ] = parsed

        count = 0
        closed_freqs: list[float] = []
        powers_order = tuple(float(p) for p in grid.power_points_dbm)
        total = len(powers_order)
        for freq in grid.frequencies:
            freq_val = float(freq)
            rnd = latest_by_freq.get(freq_val)
            if rnd is None or rnd.status is ScanRoundStatus.PROTECTION_ABORTED:
                continue
            bucket = valid_powers.get(rnd.scan_round, {}).get(freq_val, set())
            if not bucket:
                continue
            ordered = [p for p in powers_order if p in bucket]
            if rnd.status in (ScanRoundStatus.IN_PROGRESS, ScanRoundStatus.INTERRUPTED):
                count += len(ordered)
                continue
            if not (rnd.is_valid_completed and not rnd.protection_triggered):
                continue
            count += len(ordered)
            marker = markers_by_round.get(rnd.scan_round)
            if marker is None or not marker.is_frequency_completed(freq_val):
                continue
            bodies = candidate_bodies.get(rnd.scan_round, {}).get(freq_val, {})
            if self._bodies_closure_valid(bodies, ordered, powers_order):
                closed_freqs.append(freq_val)
        return count, tuple(closed_freqs)

    @staticmethod
    def _bodies_closure_valid(
        bodies: dict[float, dict[str, Any]],
        ordered: list[float],
        powers_order: tuple[float, ...],
    ) -> bool:
        """与领域 ``amplifier_point_body_values_valid`` 同源的正文闭合复核（含重建附带字段）。"""
        gains: list[float] = []
        for power in ordered:
            body = bodies.get(power)
            if body is None or not amplifier_point_body_values_valid(power, body):
                return False
            gains.append(float(body["gain_db"]))
        total = len(powers_order)
        if len(ordered) == total:
            return True
        if total < 3 or len(ordered) <= 3 or ordered != list(powers_order[: len(ordered)]):
            return False
        compression_db = bodies[ordered[-1]].get("compression_db")
        if isinstance(compression_db, bool) or not isinstance(compression_db, (int, float)):
            return False
        if not math.isfinite(float(compression_db)) or float(compression_db) <= 0:
            return False
        baseline = sum(gains[:3]) / 3.0
        return (baseline - gains[-1]) >= float(compression_db) - 1e-9

    def _valid_frequencies_for_round(
        self,
        connection: sqlite3.Connection,
        task_row: Any,
        *,
        stage_task_id: str,
        scan_round: int,
    ) -> tuple[float, ...]:
        """主功放当前轮由持久目标数据推导的已闭合频点集合。

        只接受当前轮 target 点、valid+complete 且正文含实测值；raw 行和空正文
        永远不能作为频点闭合证据。
        """
        if str(task_row["stage"]) != STAGE_AMPLIFIER:
            return ()
        rows = connection.execute(
            """
            SELECT frequency_ghz, values_json FROM points
            WHERE stage_task_id = ? AND scan_round = ?
              AND point_kind = ? AND valid = 1 AND complete = 1
            """,
            (stage_task_id, scan_round, POINT_KIND_TARGET),
        ).fetchall()
        frequencies = {
            float(row["frequency_ghz"])
            for row in rows
            if _stored_values_have_measured_value(row["values_json"])
        }
        return tuple(sorted(frequencies))

    # ------------------------------------------------------------------
    # 扫描轮次与历史
    # ------------------------------------------------------------------

    def _upsert_scan_round(
        self,
        connection: sqlite3.Connection,
        scan_round: ScanRound,
        *,
        operation: str = "save_scan_round",
    ) -> None:
        existing = connection.execute(
            "SELECT * FROM scan_rounds WHERE stage_task_id = ? AND scan_round = ?",
            (scan_round.stage_task_id, scan_round.scan_round),
        ).fetchone()
        values = (
            scan_round.status.value,
            scan_round.started_at,
            scan_round.ended_at,
            1 if scan_round.protection_triggered else 0,
        )
        if existing is None:
            _run_id, round_stage = parse_stage_task_id(scan_round.stage_task_id)
            if round_stage == STAGE_DRIVER_MAPPING:
                # 旧档可能只有点行而缺少轮次登记；缺失状态只读兼容，不推断也不
                # 回填轮次，更不得把新点写入旧点所在轮次造成跨轮拼接。
                legacy_point = connection.execute(
                    "SELECT 1 FROM points WHERE stage_task_id = ? AND scan_round = ? "
                    "LIMIT 1",
                    (scan_round.stage_task_id, scan_round.scan_round),
                ).fetchone()
                if legacy_point is not None:
                    raise ResumeStoreError(
                        "旧存档缺少扫描轮次登记，只读兼容且不允许回填轮次状态或向旧轮写入新点",
                        stage_task_id=scan_round.stage_task_id,
                        operation=operation,
                    )
            connection.execute(
                """
                INSERT INTO scan_rounds (
                    stage_task_id, scan_round, status, started_at,
                    ended_at, protection_triggered
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (scan_round.stage_task_id, scan_round.scan_round, *values),
            )
            return
        stored = (
            existing["status"],
            existing["started_at"],
            existing["ended_at"],
            int(existing["protection_triggered"]),
        )
        if stored == values:
            return
        if existing["status"] == ScanRoundStatus.IN_PROGRESS.value:
            if existing["started_at"] != scan_round.started_at:
                raise ResumeStoreError(
                    "扫描轮次开始时间不允许原地改写",
                    stage_task_id=scan_round.stage_task_id,
                    operation="save_scan_round",
                )
            connection.execute(
                """
                UPDATE scan_rounds SET status = ?, started_at = ?, ended_at = ?,
                    protection_triggered = ?
                WHERE stage_task_id = ? AND scan_round = ?
                """,
                (*values, scan_round.stage_task_id, scan_round.scan_round),
            )
            return
        raise ResumeStoreError(
            "扫描轮次已结束，旧轮次只读可查看，不允许原地改写",
            stage_task_id=scan_round.stage_task_id,
            operation="save_scan_round",
        )

    def save_scan_round(self, stage_task_id: str, scan_round: ScanRound) -> None:
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(scan_round, ScanRound):
            raise TypeError("scan_round 必须是 ScanRound")
        if scan_round.stage_task_id != stage_task_id:
            raise ResumeStoreError("扫描轮次不属于目标阶段任务")
        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id)
            task = self._require_task(connection, stage_task_id)
            self._require_measuring(
                task, stage_task_id=stage_task_id, operation="save_scan_round"
            )
            self._upsert_scan_round(
                connection, scan_round, operation="save_scan_round"
            )
            if str(task["stage"]) == STAGE_AMPLIFIER:
                grid = self._grid_from_stage_row(task)
                count, _valid_frequencies = self._amplifier_union_progress(
                    connection, task, stage_task_id=stage_task_id, grid=grid
                )
                connection.execute(
                    """
                    UPDATE progress_snapshots
                    SET committed_valid_points = ?,
                        last_valid_points = CASE
                            WHEN last_scan_round IS NULL THEN NULL ELSE ?
                        END
                    WHERE stage_task_id = ?
                    """,
                    (count, count, stage_task_id),
                )

    def save_attempt(self, stage_task_id: str, attempt: AttemptRecord) -> None:
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(attempt, AttemptRecord):
            raise TypeError("attempt 必须是 AttemptRecord")
        if attempt.stage_task_id != stage_task_id:
            raise ResumeStoreError("尝试记录不属于目标阶段任务")
        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id)
            self._require_task(connection, stage_task_id)
            self._save_attempt_row(connection, stage_task_id, attempt)

    def _save_attempt_row(
        self,
        connection: sqlite3.Connection,
        stage_task_id: str,
        attempt: AttemptRecord,
    ) -> None:
        """在既有写事务连接上保存单条尝试（及关联中断）行，供单条与批量共用。"""
        existing = connection.execute(
            "SELECT * FROM attempts WHERE stage_task_id = ? AND attempt_id = ?",
            (stage_task_id, attempt.attempt_id),
        ).fetchone()
        values = (
            attempt.started_at,
            attempt.ended_at,
            attempt.outcome.value,
        )
        if existing is None:
            connection.execute(
                """
                INSERT INTO attempts (
                    stage_task_id, attempt_id, started_at, ended_at, outcome
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (stage_task_id, attempt.attempt_id, *values),
            )
        else:
            stored = (
                existing["started_at"],
                existing["ended_at"],
                existing["outcome"],
            )
            if existing["started_at"] != attempt.started_at:
                raise ResumeStoreError(
                    "尝试开始时间不允许原地改写",
                    stage_task_id=stage_task_id,
                    operation="save_attempt",
                )
            if stored != values and existing["outcome"] != AttemptOutcome.ACTIVE.value:
                raise ResumeStoreError(
                    "已结束的尝试记录不允许原地改写",
                    stage_task_id=stage_task_id,
                    operation="save_attempt",
                )
            if stored != values:
                connection.execute(
                    """
                    UPDATE attempts SET started_at = ?, ended_at = ?, outcome = ?
                    WHERE stage_task_id = ? AND attempt_id = ?
                    """,
                    (*values, stage_task_id, attempt.attempt_id),
                )
        if attempt.interruption is not None:
            self._save_interruption_row(connection, attempt.interruption)

    def close_stale_active_attempts(
        self,
        run_id: str,
        *,
        stage_task_id: str | None = None,
    ) -> tuple[AttemptRecord, ...]:
        self._ensure_writable()
        try:
            checked_run_id = validate_run_id_for_resume(run_id)
        except ResumeContractError as error:
            raise ResumeStoreError(
                str(error),
                operation="close_stale_active_attempts",
                reason_code="invalid_run_id",
            ) from error
        if stage_task_id is not None:
            try:
                target_run_id, _stage = parse_stage_task_id(stage_task_id)
            except ResumeContractError as error:
                raise ResumeStoreError(
                    str(error),
                    stage_task_id=stage_task_id,
                    operation="close_stale_active_attempts",
                    reason_code="invalid_stage_task_id",
                ) from error
            if target_run_id != checked_run_id:
                raise ResumeStoreError(
                    "stage_task_id 归属容器与 run_id 不一致",
                    stage_task_id=stage_task_id,
                    operation="close_stale_active_attempts",
                    reason_code="stage_task_container_mismatch",
                )

        closed: list[AttemptRecord] = []
        try:
            with self._transaction() as connection:
                query = "SELECT stage_task_id FROM stage_tasks WHERE run_id = ?"
                params: tuple[Any, ...] = (checked_run_id,)
                if stage_task_id is not None:
                    query += " AND stage_task_id = ?"
                    params = (checked_run_id, stage_task_id)
                query += " ORDER BY stage_task_id"
                targets = [
                    str(row["stage_task_id"])
                    for row in connection.execute(query, params).fetchall()
                ]
                for target_id in targets:
                    self._ensure_integrity(connection, stage_task_id=target_id)
                    task_row = self._require_task(connection, target_id)
                    active_rows = connection.execute(
                        "SELECT attempt_id, started_at FROM attempts "
                        "WHERE stage_task_id = ? AND outcome = ? ORDER BY attempt_id",
                        (target_id, AttemptOutcome.ACTIVE.value),
                    ).fetchall()
                    if not active_rows:
                        continue
                    position = self._read_progress(
                        connection, target_id, task_row
                    ).last_committed
                    for active_row in active_rows:
                        attempt_id = int(active_row["attempt_id"])
                        started_at = str(active_row["started_at"])
                        interruption = InterruptionRecord(
                            stage_task_id=target_id,
                            attempt_id=attempt_id,
                            started_at=started_at,
                            interrupted_at=None,
                            time_known=False,
                            reason_known=False,
                            kind=None,
                            abnormal=True,
                            recovery_position=position,
                        )
                        record = AttemptRecord(
                            stage_task_id=target_id,
                            attempt_id=attempt_id,
                            started_at=started_at,
                            ended_at=None,
                            outcome=AttemptOutcome.INTERRUPTED,
                            interruption=interruption,
                        )
                        self._save_attempt_row(connection, target_id, record)
                        closed.append(record)
        except resume_schema.ResumeSchemaError as error:
            raise ResumeStoreError(
                str(error),
                operation="close_stale_active_attempts",
                reason_code=error.reason_code or "schema_version_unsupported",
            ) from error
        return tuple(closed)

    def _save_interruption_row(
        self, connection: sqlite3.Connection, interruption: InterruptionRecord
    ) -> None:
        existing = connection.execute(
            "SELECT * FROM interruptions WHERE stage_task_id = ? AND attempt_id = ?",
            (interruption.stage_task_id, interruption.attempt_id),
        ).fetchone()
        values = (
            interruption.started_at,
            interruption.interrupted_at,
            1 if interruption.time_known else 0,
            1 if interruption.reason_known else 0,
            None if interruption.kind is None else interruption.kind.value,
            1 if interruption.abnormal else 0,
            None
            if interruption.recovery_position is None
            else _json_text(self._position_to_dict(interruption.recovery_position)),
        )
        if existing is None:
            connection.execute(
                """
                INSERT INTO interruptions (
                    stage_task_id, attempt_id, started_at, interrupted_at,
                    time_known, reason_known, kind, abnormal,
                    recovery_position_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (interruption.stage_task_id, interruption.attempt_id, *values),
            )
            return
        stored = (
            existing["started_at"],
            existing["interrupted_at"],
            int(existing["time_known"]),
            int(existing["reason_known"]),
            existing["kind"],
            int(existing["abnormal"]),
            existing["recovery_position_json"],
        )
        if stored != values:
            raise ResumeStoreError(
                "中断记录不允许原地改写",
                stage_task_id=interruption.stage_task_id,
                operation="save_interruption",
            )

    def save_interruption(
        self, stage_task_id: str, interruption: InterruptionRecord
    ) -> None:
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(interruption, InterruptionRecord):
            raise TypeError("interruption 必须是 InterruptionRecord")
        if interruption.stage_task_id != stage_task_id:
            raise ResumeStoreError("中断记录不属于目标阶段任务")
        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id)
            self._require_task(connection, stage_task_id)
            self._save_interruption_row(connection, interruption)

    def save_recovery(self, stage_task_id: str, recovery: RecoveryRecord) -> None:
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(recovery, RecoveryRecord):
            raise TypeError("recovery 必须是 RecoveryRecord")
        if recovery.stage_task_id != stage_task_id:
            raise ResumeStoreError("恢复记录不属于目标阶段任务")
        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id)
            self._require_task(connection, stage_task_id)
            existing = connection.execute(
                "SELECT * FROM recoveries WHERE stage_task_id = ? AND attempt_id = ?",
                (stage_task_id, recovery.attempt_id),
            ).fetchone()
            values = (
                recovery.resumed_at,
                _json_text(self._start_position_to_dict(recovery.start_position)),
                1 if recovery.explicit_continue else 0,
                recovery.safety_check_id,
                1 if recovery.protection_rescan else 0,
            )
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO recoveries (
                        stage_task_id, attempt_id, resumed_at, start_position_json,
                        explicit_continue, safety_check_id, protection_rescan
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (stage_task_id, recovery.attempt_id, *values),
                )
                return
            stored = (
                existing["resumed_at"],
                existing["start_position_json"],
                int(existing["explicit_continue"]),
                existing["safety_check_id"],
                int(existing["protection_rescan"]),
            )
            if stored != values:
                raise ResumeStoreError(
                    "恢复记录不允许原地改写",
                    stage_task_id=stage_task_id,
                    operation="save_recovery",
                )

    def save_protection(self, stage_task_id: str, protection: ProtectionRecord) -> None:
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(protection, ProtectionRecord):
            raise TypeError("protection 必须是 ProtectionRecord")
        if protection.stage_task_id != stage_task_id:
            raise ResumeStoreError("保护记录不属于目标阶段任务")
        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id)
            task = self._require_task(connection, stage_task_id)
            self._require_measuring(
                task, stage_task_id=stage_task_id, operation="save_protection"
            )
            values = (
                1 if protection.triggered else 0,
                1 if protection.active else 0,
                1 if protection.operator_cleared else 0,
                1 if protection.armed else 0,
                protection.trigger_reason,
                protection.triggered_round,
                None
                if protection.triggered_point is None
                else _json_text(self._point_to_dict(protection.triggered_point)),
                protection.cleared_at,
                self._clock(),
            )
            if not self._has_armed_column(connection):
                # 旧档无 ``armed`` 列：只保留触发/清除字段，绝不 ALTER 旧档结构。
                values = values[:3] + values[4:]
                connection.execute(
                    """
                    INSERT INTO protection_states (
                        stage_task_id, triggered, active, operator_cleared,
                        trigger_reason, triggered_round, triggered_point_json,
                        cleared_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (stage_task_id) DO UPDATE SET
                        triggered = excluded.triggered,
                        active = excluded.active,
                        operator_cleared = excluded.operator_cleared,
                        trigger_reason = excluded.trigger_reason,
                        triggered_round = excluded.triggered_round,
                        triggered_point_json = excluded.triggered_point_json,
                        cleared_at = excluded.cleared_at,
                        updated_at = excluded.updated_at
                    """,
                    (stage_task_id, *values),
                )
                return
            connection.execute(
                """
                INSERT INTO protection_states (
                    stage_task_id, triggered, active, operator_cleared, armed,
                    trigger_reason, triggered_round, triggered_point_json,
                    cleared_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (stage_task_id) DO UPDATE SET
                    triggered = excluded.triggered,
                    active = excluded.active,
                    operator_cleared = excluded.operator_cleared,
                    armed = excluded.armed,
                    trigger_reason = excluded.trigger_reason,
                    triggered_round = excluded.triggered_round,
                    triggered_point_json = excluded.triggered_point_json,
                    cleared_at = excluded.cleared_at,
                    updated_at = excluded.updated_at
                """,
                (stage_task_id, *values),
            )

    # ------------------------------------------------------------------
    # 交付状态
    # ------------------------------------------------------------------

    def transition_delivery_status(
        self, request: DeliveryTransitionRequest
    ) -> DeliveryTransitionDecision:
        self._ensure_writable()
        if not isinstance(request, DeliveryTransitionRequest):
            raise TypeError("request 必须是 DeliveryTransitionRequest")
        with self._transaction() as connection:
            self._ensure_integrity(
                connection, stage_task_id=request.stage_task_id, structural=True
            )
            row = self._active_stage_task_or_raise(
                connection,
                request.stage_task_id,
                operation="transition_delivery_status",
            )
            current = TaskDeliveryStatus(row["delivery_status"])
            if current is not request.expected_current:
                raise ResumeStoreError(
                    "交付状态已被其他操作改变，拒绝基于旧状态写入",
                    stage_task_id=request.stage_task_id,
                    operation="transition_delivery_status",
                )
            decision = evaluate_delivery_transition(
                current,
                request.target,
                request.facts,
                delivery_reason=request.delivery_reason,
            )
            if decision.conflict:
                self._persist_unresolved_intent(
                    connection, request.stage_task_id, decision
                )
                return decision
            if not decision.allowed:
                return decision
            if (
                current is TaskDeliveryStatus.MEASURING
                and request.target is TaskDeliveryStatus.PENDING_PUBLISH
                and not self._persisted_measurement_complete(
                    connection, request.stage_task_id
                )
            ):
                return DeliveryTransitionDecision(
                    allowed=False,
                    from_status=current,
                    to_status=current,
                    reason_code="persisted_measurement_incomplete",
                )
            reason = self._delivery_reason_for(request, decision)
            connection.execute(
                """
                UPDATE stage_tasks SET delivery_status = ?, delivery_reason = ?
                WHERE stage_task_id = ?
                """,
                (request.target.value, reason, request.stage_task_id),
            )
            return decision

    _PUBLISH_INTENT_COLUMNS = (
        "stage_task_id", "run_id", "measurement_type", "stage", "created_at",
        "schema_version", "formal_status", "operation_id", "status", "updated_at",
        "measurement_id", "result_path", "staging_path", "planned_sha256",
        "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
        "reason",
    )
    _PUBLISH_INTENT_PRECOMPUTED_COLUMNS = (
        "measurement_id", "result_path", "staging_path", "planned_sha256",
        "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
    )
    _HEX64_CHARS = frozenset("0123456789abcdef")

    @staticmethod
    def _is_sha256_hex(value: Any) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(ch in SqliteResumeStore._HEX64_CHARS for ch in value)
        )

    def _validate_publish_intent_plan_fields(
        self, payload: Mapping[str, Any], *, require_full_plan: bool
    ) -> None:
        """校验八个预计算列同 NULL/全非 NULL 与公式/路径/摘要一致（防伪造）。"""
        from application.resume.formal_result_builder import (
            FormalResultBuildError,
            canonical_json_bytes,
            compute_measurement_id,
            result_path_for,
            sha256_hex,
            staging_path_for,
            validate_source_rounds,
        )

        precomputed = self._PUBLISH_INTENT_PRECOMPUTED_COLUMNS
        non_null_count = sum(payload.get(key) is not None for key in precomputed)
        if non_null_count not in (0, len(precomputed)):
            raise ResumeStoreError(
                "八个预计算列必须全 NULL 或全非 NULL",
                stage_task_id=str(payload.get("stage_task_id")),
                operation="validate_publish_intent",
                reason_code="publish_intent_precomputed_partial_null",
            )
        if require_full_plan and non_null_count == 0:
            raise ResumeStoreError(
                "pending/registered 意图八个预计算列必须全非 NULL",
                stage_task_id=str(payload.get("stage_task_id")),
                operation="validate_publish_intent",
                reason_code="publish_intent_precomputed_missing",
            )
        if non_null_count == 0:
            return

        stage = str(payload["stage"])
        stage_task_id = str(payload["stage_task_id"])
        measurement_id = payload["measurement_id"]
        operation_id = payload["operation_id"]
        if not isinstance(measurement_id, str) or not measurement_id.strip():
            raise ResumeStoreError(
                "measurement_id 必须非空",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_invalid_identity",
            )
        try:
            expected_result_path = result_path_for(stage, measurement_id)
            expected_staging_path = staging_path_for(
                stage, measurement_id, str(operation_id)
            )
        except FormalResultBuildError as error:
            raise ResumeStoreError(
                str(error),
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_path_conflict",
            ) from error
        if payload["result_path"] != expected_result_path:
            raise ResumeStoreError(
                "result_path 不符合冻结公式",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_path_conflict",
            )
        if payload["staging_path"] != expected_staging_path:
            raise ResumeStoreError(
                "staging_path 不符合冻结公式",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_path_conflict",
            )
        size_bytes = payload["size_bytes"]
        if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
            raise ResumeStoreError(
                "size_bytes 必须是正整数",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_invalid_size",
            )
        if (
            not self._is_sha256_hex(payload["planned_sha256"])
            or not self._is_sha256_hex(payload["source_rounds_digest"])
            or not self._is_sha256_hex(payload["points_digest"])
        ):
            raise ResumeStoreError(
                "摘要字段必须是 64 位小写 hex",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_invalid_digest",
            )
        try:
            raw_rounds = json.loads(str(payload["source_rounds"]))
        except ValueError as error:
            raise ResumeStoreError(
                f"source_rounds 不是合法 JSON: {error}",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_invalid_source_rounds",
            ) from error
        try:
            rounds_mapping = validate_source_rounds(stage, raw_rounds)
            canonical_rounds_text = canonical_json_bytes(rounds_mapping).decode("utf-8")
        except FormalResultBuildError as error:
            raise ResumeStoreError(
                str(error),
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_invalid_source_rounds",
            ) from error
        if str(payload["source_rounds"]) != canonical_rounds_text:
            raise ResumeStoreError(
                "source_rounds 列不是规范 canonical JSON",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_invalid_source_rounds",
            )
        recomputed_rounds_digest = sha256_hex(canonical_rounds_text.encode("utf-8"))
        if recomputed_rounds_digest != payload["source_rounds_digest"]:
            raise ResumeStoreError(
                "source_rounds_digest 与 source_rounds 不匹配",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_digest_conflict",
            )
        expected_measurement_id = compute_measurement_id(
            stage_task_id,
            stage,
            str(payload["source_rounds_digest"]),
            str(payload["points_digest"]),
        )
        if measurement_id != expected_measurement_id:
            raise ResumeStoreError(
                "measurement_id 不符合冻结公式",
                stage_task_id=stage_task_id,
                operation="validate_publish_intent",
                reason_code="publish_intent_digest_conflict",
            )

    def _frozen_config_for_publish(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> Mapping[str, Any] | None:
        row = connection.execute(
            "SELECT kind, body, sha256, byte_size FROM frozen_documents "
            "WHERE stage_task_id = ? AND kind = 'config'",
            (stage_task_id,),
        ).fetchone()
        if row is None:
            return None
        body = bytes(row["body"])
        try:
            self._ensure_frozen_documents((row,))
        except ResumeStoreCorruptionError as error:
            raise ResumeStoreCorruptionError(
                str(error),
                stage_task_id=stage_task_id,
                operation="read_formal_publish_snapshot",
                reason_code=error.reason_code or "frozen_document_corrupt",
            ) from error
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise ResumeStoreCorruptionError(
                f"冻结正文 {row['kind']} 不是合法 UTF-8 JSON: {error}",
                stage_task_id=stage_task_id,
                operation="read_formal_publish_snapshot",
                reason_code="frozen_document_corrupt",
            ) from error
        if not isinstance(decoded, dict):
            raise ResumeStoreCorruptionError(
                f"冻结正文 {row['kind']} 必须是 JSON 对象",
                stage_task_id=stage_task_id,
                operation="read_formal_publish_snapshot",
                reason_code="frozen_document_corrupt",
            )
        inner = decoded.get("run_config")
        if isinstance(inner, Mapping):
            return inner
        return decoded

    def mark_publish_intent_conflict_unresolved(
        self,
        stage_task_id: str,
        *,
        reason: str,
        operation_id: str | None = None,
    ) -> Mapping[str, Any] | None:
        """冲突/不可重建阻断专用原语：仅将库内已有目标 intent 行标为 ``unresolved``。

        - 只更新库内已存在行的 ``status``/``reason``/``updated_at``，**绝不修改八列预计算值**
          与其它固定列，也**绝不因八列公式或固定元数据与当前任务不符而拒绝落 unresolved**；
        - 库内目标行不存在时返回 ``None``，**绝不 INSERT 新行**；
        - 已持久 ``unresolved`` 的行原样返回，不改写首个非空 ``reason``（跨重启幂等不回退）；
        - 严格保留 ``_transaction`` 写前 schema 版本守卫、``PRAGMA quick_check`` 物理 CHECK
          完整性守卫与墓碑/已删行拒绝语义（物理 CHECK/quick_check 失败时拒绝写入，不绕过
          完整性检查；绝不复活已删 ``stage_tasks`` 行、绝不修改墓碑表）。
        """
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ResumeStoreError(
                "unresolved intent reason 必须非空且非空白",
                stage_task_id=stage_task_id,
                operation="mark_publish_intent_conflict_unresolved",
                reason_code="publish_intent_reason_required",
            )
        reason_text = reason.strip()
        with self._transaction() as connection:
            try:
                resume_schema.ensure_resume_schema(connection)
            except resume_schema.ResumeSchemaError as error:
                raise ResumeStoreError(
                    str(error),
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent_conflict_unresolved",
                    reason_code=getattr(error, "reason_code", None) or "schema_version_unsupported",
                ) from error
            self._quick_check(connection)
            if self._tombstone_exists(connection, stage_task_id):
                raise ResumeStoreError(
                    "目标阶段已删除/存在墓碑，拒绝写入发布意图",
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent_conflict_unresolved",
                    reason_code="stage_task_retired",
                )
            task = connection.execute(
                "SELECT stage_task_id FROM stage_tasks WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchone()
            if task is None:
                raise ResumeStoreError(
                    f"阶段任务不存在: {stage_task_id}",
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent_conflict_unresolved",
                    reason_code="stage_task_not_found",
                )

            target_row = None
            if operation_id is not None:
                target_row = connection.execute(
                    "SELECT * FROM publish_intents WHERE stage_task_id = ? "
                    "AND operation_id = ?",
                    (stage_task_id, operation_id),
                ).fetchone()
            if target_row is None:
                # 调用方给了库外候选 intent 的 operation_id 时，仍只定位库内已有目标行更新。
                target_row = connection.execute(
                    "SELECT * FROM publish_intents WHERE stage_task_id = ? "
                    "ORDER BY CASE WHEN status = 'pending' THEN 0 "
                    "WHEN status = 'registered' THEN 1 ELSE 2 END, "
                    "updated_at DESC, operation_id ASC LIMIT 1",
                    (stage_task_id,),
                ).fetchone()
            if target_row is None:
                return None

            if target_row["status"] == "unresolved" and (
                isinstance(target_row["reason"], str) and target_row["reason"].strip()
            ):
                return dict(target_row)

            try:
                connection.execute(
                    "UPDATE publish_intents SET status = 'unresolved', reason = ?, "
                    "updated_at = ? WHERE stage_task_id = ? AND operation_id = ?",
                    (reason_text, self._clock(), stage_task_id, target_row["operation_id"]),
                )
            except sqlite3.IntegrityError as error:
                raise ResumeStoreError(
                    f"unresolved intent 更新违反约束: {error}",
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent_conflict_unresolved",
                    reason_code="publish_intent_constraint_conflict",
                ) from error
            updated = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                (stage_task_id, target_row["operation_id"]),
            ).fetchone()
            return dict(updated)

    def record_unresolved_publish_intent(
        self,
        stage_task_id: str,
        *,
        reason: str,
        operation_id: str | None = None,
        precomputed_intent: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any] | None:
        """单事务持久/保持目标阶段 ``unresolved`` intent；不复活已删行、不改墓碑。

        已存在对应意图行时仅改 ``status='unresolved'`` 与非空 ``reason``，已真实预计算的
        八列保持逐字段不变；尚无目标行且任务未删除时插入新 ``unresolved`` 行（未给
        ``precomputed_intent`` 则八列全 NULL，给出则校验并写入真实预计算值）。
        若目标行已不存在或墓碑已存在，抛 ``ResumeStoreError(stage_task_retired)``，
        不写任何 intent、不重建 ``stage_tasks``、不触碰墓碑表。
        """
        self._ensure_writable()
        parse_stage_task_id(stage_task_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ResumeStoreError(
                "unresolved intent reason 必须非空且非空白",
                stage_task_id=stage_task_id,
                operation="record_unresolved_publish_intent",
                reason_code="publish_intent_reason_required",
            )
        full: Mapping[str, Any] | None = None
        if precomputed_intent is not None:
            normalized = self._normalize_publish_intent_input(precomputed_intent)
            normalized["status"] = "unresolved"
            normalized["reason"] = reason.strip()
            self._validate_publish_intent_plan_fields(normalized, require_full_plan=True)
            full = normalized
        with self._transaction() as connection:
            if precomputed_intent is None:
                # 纯 R5/冲突阻断标记（八列全 NULL，不携带任何正文）：保留 schema 版本守卫与物理
                # quick_check 守卫，但不以冻结正文应用层 SHA 阻断落盘（冻结损坏正需落 unresolved）。
                try:
                    resume_schema.ensure_resume_schema(connection)
                except resume_schema.ResumeSchemaError as error:
                    raise ResumeStoreError(
                        str(error),
                        stage_task_id=stage_task_id,
                        operation="record_unresolved_publish_intent",
                        reason_code=getattr(error, "reason_code", None)
                        or "schema_version_unsupported",
                    ) from error
                self._quick_check(connection)
            else:
                self._ensure_integrity(
                    connection, stage_task_id=stage_task_id, structural=True
                )
            if self._tombstone_exists(connection, stage_task_id):
                raise ResumeStoreError(
                    "目标阶段已删除/存在墓碑，拒绝写入发布意图",
                    stage_task_id=stage_task_id,
                    operation="record_unresolved_publish_intent",
                    reason_code="stage_task_retired",
                )
            task = self._require_task(connection, stage_task_id)
            if full is not None:
                self._validate_intent_fixed_metadata_matches_task(full, task)

            target_row = None
            if operation_id is not None:
                target_row = connection.execute(
                    "SELECT * FROM publish_intents WHERE stage_task_id = ? "
                    "AND operation_id = ?",
                    (stage_task_id, operation_id),
                ).fetchone()
            if target_row is None and full is not None:
                target_row = connection.execute(
                    "SELECT * FROM publish_intents WHERE stage_task_id = ? "
                    "AND operation_id = ?",
                    (stage_task_id, full["operation_id"]),
                ).fetchone()
            if target_row is None and operation_id is None and full is None:
                target_row = connection.execute(
                    "SELECT * FROM publish_intents WHERE stage_task_id = ? "
                    "AND status IN ('pending', 'unresolved') "
                    "ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, "
                    "updated_at DESC, operation_id LIMIT 1",
                    (stage_task_id,),
                ).fetchone()

            reason_text = reason.strip()
            now = self._clock()
            if target_row is not None:
                if target_row["status"] == "unresolved" and (
                    isinstance(target_row["reason"], str) and target_row["reason"].strip()
                ):
                    # 已持久 unresolved 不回退、不改写首个非空原因，保证跨重启幂等稳定。
                    return dict(target_row)
                try:
                    connection.execute(
                        "UPDATE publish_intents SET status = 'unresolved', reason = ?, "
                        "updated_at = ? WHERE stage_task_id = ? AND operation_id = ?",
                        (reason_text, now, stage_task_id, target_row["operation_id"]),
                    )
                except sqlite3.IntegrityError as error:
                    raise ResumeStoreError(
                        f"unresolved intent 更新违反约束: {error}",
                        stage_task_id=stage_task_id,
                        operation="record_unresolved_publish_intent",
                        reason_code="publish_intent_constraint_conflict",
                    ) from error
                updated = connection.execute(
                    "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                    (stage_task_id, target_row["operation_id"]),
                ).fetchone()
                return dict(updated)

            if full is not None:
                values = dict(full, updated_at=now)
            else:
                values = {
                    "stage_task_id": stage_task_id,
                    "run_id": str(task["run_id"]),
                    "measurement_type": str(task["measurement_type"]),
                    "stage": str(task["stage"]),
                    "created_at": str(task["created_at"]),
                    "schema_version": str(task["formal_result_schema_version"]),
                    "formal_status": str(task["formal_result_status"]),
                    "operation_id": operation_id or f"unresolved-{uuid4().hex}",
                    "status": "unresolved",
                    "updated_at": now,
                    "measurement_id": None,
                    "result_path": None,
                    "staging_path": None,
                    "planned_sha256": None,
                    "size_bytes": None,
                    "source_rounds": None,
                    "source_rounds_digest": None,
                    "points_digest": None,
                    "reason": reason_text,
                }
            try:
                columns = ", ".join(self._PUBLISH_INTENT_COLUMNS)
                placeholders = ", ".join(f":{name}" for name in self._PUBLISH_INTENT_COLUMNS)
                connection.execute(
                    f"INSERT INTO publish_intents ({columns}) VALUES ({placeholders})",
                    values,
                )
            except sqlite3.IntegrityError as error:
                raise ResumeStoreError(
                    f"unresolved intent 插入违反约束: {error}",
                    stage_task_id=stage_task_id,
                    operation="record_unresolved_publish_intent",
                    reason_code="publish_intent_constraint_conflict",
                ) from error
            row = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                (stage_task_id, values["operation_id"]),
            ).fetchone()
            return dict(row)

    def read_formal_publish_snapshot(self, stage_task_id: str) -> Mapping[str, Any]:
        """只读返回目标阶段的固定元数据、网格、轮次、点与保护/完成事实（单快照）。"""
        from application.resume.formal_result_builder import (
            FormalResultBuildError,
            SourceRoundSelectionError,
            project_point_entries,
            select_formal_source_rounds,
        )

        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            connection.execute("BEGIN")
            task = self._require_task(connection, stage_task_id)
            retired = self._tombstone_exists(connection, stage_task_id)
            grid = self._grid_from_stage_row(task)
            scan_rounds = self._read_rounds(connection, stage_task_id)
            try:
                committed_points = self._read_points(connection, stage_task_id)
            except ResumeStoreError as error:
                raise ResumeStoreError(
                    str(error),
                    stage_task_id=stage_task_id,
                    operation="read_formal_publish_snapshot",
                    reason_code=error.reason_code or "point_json_corrupt",
                ) from error
            except (ResumeContractError, TypeError, ValueError, KeyError) as error:
                raise ResumeStoreCorruptionError(
                    f"点正文 JSON/结构损坏不可重建: {error}",
                    stage_task_id=stage_task_id,
                    operation="read_formal_publish_snapshot",
                    reason_code="point_json_corrupt",
                ) from error
            markers_by_round = self._markers_by_round(connection, stage_task_id)
            protection_record = self._read_protection(connection, stage_task_id)
            protection_dict = (
                None
                if protection_record is None
                else {
                    "stage_task_id": protection_record.stage_task_id,
                    "triggered": protection_record.triggered,
                    "active": protection_record.active,
                    "operator_cleared": protection_record.operator_cleared,
                    "armed": protection_record.armed,
                    "blocks_resume": protection_record.blocks_resume,
                    "triggered_round": protection_record.triggered_round,
                    "trigger_reason": protection_record.trigger_reason,
                }
            )
            measurement_complete = False
            if not retired:
                try:
                    measurement_complete = self._persisted_measurement_complete(
                        connection, stage_task_id
                    )
                except (ResumeStoreError, ResumeContractError, ValueError, TypeError):
                    measurement_complete = False

            source_rounds: Mapping[str, Any] | None = None
            point_entries: tuple[Mapping[str, Any], ...] = ()
            selected_points: tuple[CommittedPoint, ...] = ()
            source_round_error: str | None = None
            stage = str(task["stage"])
            try:
                selected_mapping, selected_points = select_formal_source_rounds(
                    stage,
                    grid,
                    scan_rounds,
                    committed_points,
                    markers_by_round=markers_by_round,
                    protection=protection_record,
                )
                source_rounds = selected_mapping
                point_entries = project_point_entries(
                    stage, grid, selected_points, selected_mapping
                )
            except SourceRoundSelectionError as error:
                # 源轮次选择本身失败：builder 未运行，source_rounds 与 point_entries 均不可用。
                source_rounds = None
                selected_points = ()
                point_entries = ()
                source_round_error = error.reason_code
            except FormalResultBuildError as error:
                # 源轮次已选出，但点数值/投影预检失败（如非有限测量值）：source_rounds 仍保留，
                # 但 point_entries 为空触发 builder 预计算未完成分支（八列全 NULL、不伪造身份）。
                point_entries = ()
                source_round_error = error.reason_code
            except (ResumeContractError, ValueError, TypeError):
                source_round_error = "source_round_conflict"

            config = self._frozen_config_for_publish(connection, stage_task_id)
            summary_progress = self._read_progress(connection, stage_task_id, task)
            return {
                "task": dict(task),
                "grid": grid,
                "rounds": scan_rounds,
                "points": committed_points,
                "selected_points": selected_points,
                "markers_by_round": markers_by_round,
                "progress": summary_progress,
                "protection": protection_dict,
                "protection_record": protection_record,
                "source_rounds": source_rounds,
                "source_round_error": source_round_error,
                "point_entries": point_entries if point_entries else None,
                "config": config,
                "retired": retired,
                "measurement_complete": bool(measurement_complete),
            }

    def _normalize_publish_intent_input(
        self, intent: Mapping[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(intent, Mapping):
            raise TypeError("intent 必须是映射")
        if set(intent) != set(self._PUBLISH_INTENT_COLUMNS):
            missing = sorted(set(self._PUBLISH_INTENT_COLUMNS) - set(intent))
            extra = sorted(set(intent) - set(self._PUBLISH_INTENT_COLUMNS))
            raise ResumeStoreError(
                f"发布意图字段与冻结 schema 不一致 missing={missing} extra={extra}",
                operation="publish_intent",
                reason_code="publish_intent_fields_conflict",
            )
        payload = {key: intent[key] for key in self._PUBLISH_INTENT_COLUMNS}
        for key in (
            "stage_task_id", "run_id", "measurement_type", "stage", "created_at",
            "schema_version", "formal_status", "operation_id", "status", "updated_at",
        ):
            value = payload[key]
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ResumeStoreError(
                    f"intent.{key} 必须是非空且无首尾空白的字符串",
                    operation="publish_intent",
                    reason_code="publish_intent_invalid_field",
                )
        if payload["status"] not in ("pending", "unresolved", "registered"):
            raise ResumeStoreError(
                f"intent.status 非法: {payload['status']!r}",
                operation="publish_intent",
                reason_code="publish_intent_invalid_status",
            )
        return payload

    def create_publish_intent(self, intent: Mapping[str, Any]) -> Mapping[str, Any]:
        """在同一事务重验资格/固定元数据并持久化 pending 或 unresolved 意图。"""
        self._ensure_writable()
        payload = self._normalize_publish_intent_input(intent)
        if payload["status"] == "registered":
            raise ResumeStoreError(
                "首次创建发布意图只能是 pending 或 unresolved",
                stage_task_id=payload["stage_task_id"],
                operation="create_publish_intent",
                reason_code="publish_intent_invalid_status",
            )
        stage_task_id = payload["stage_task_id"]
        parse_stage_task_id(stage_task_id)
        self._validate_publish_intent_plan_fields(
            payload, require_full_plan=(payload["status"] == "pending")
        )
        with self._transaction() as connection:
            self._ensure_integrity(connection, stage_task_id=stage_task_id, structural=True)
            task = self._active_stage_task_or_raise(
                connection, stage_task_id, operation="create_publish_intent"
            )
            self._validate_intent_fixed_metadata_matches_task(payload, task)
            if payload["status"] == "pending":
                if task["delivery_status"] != TaskDeliveryStatus.PENDING_PUBLISH.value:
                    raise ResumeStoreError(
                        "首次正式发布只允许 PENDING_PUBLISH 阶段",
                        stage_task_id=stage_task_id,
                        operation="create_publish_intent",
                        reason_code="stage_not_publishable",
                    )
                if not self._persisted_measurement_complete(connection, stage_task_id):
                    raise ResumeStoreError(
                        "阶段任务测量未完成或存在保护状态",
                        stage_task_id=stage_task_id,
                        operation="create_publish_intent",
                        reason_code="measurement_incomplete",
                    )
            existing = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                (stage_task_id, payload["operation_id"]),
            ).fetchone()
            if existing is not None:
                if any(
                    existing[key] != payload[key]
                    for key in self._PUBLISH_INTENT_COLUMNS
                    if key != "updated_at"
                ):
                    raise ResumeStoreError(
                        "相同 operation_id 的发布意图内容不一致",
                        stage_task_id=stage_task_id,
                        operation="create_publish_intent",
                        reason_code="publish_intent_conflict",
                    )
                return dict(existing)
            try:
                columns = ", ".join(self._PUBLISH_INTENT_COLUMNS)
                placeholders = ", ".join(f":{name}" for name in self._PUBLISH_INTENT_COLUMNS)
                connection.execute(
                    f"INSERT INTO publish_intents ({columns}) VALUES ({placeholders})",
                    payload,
                )
            except sqlite3.IntegrityError as error:
                raise ResumeStoreError(
                    f"发布意图违反唯一约束或 CHECK: {error}",
                    stage_task_id=stage_task_id,
                    operation="create_publish_intent",
                    reason_code="publish_intent_constraint_conflict",
                ) from error
            row = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                (stage_task_id, payload["operation_id"]),
            ).fetchone()
            return dict(row)

    @staticmethod
    def _validate_intent_fixed_metadata_matches_task(
        payload: Mapping[str, Any], task: Any
    ) -> None:
        expected = {
            "run_id": task["run_id"],
            "stage": task["stage"],
            "measurement_type": task["measurement_type"],
            "created_at": task["created_at"],
            "schema_version": task["formal_result_schema_version"],
            "formal_status": task["formal_result_status"],
        }
        if any(payload[key] != value for key, value in expected.items()):
            raise ResumeStoreError(
                "发布意图固定元数据与目标阶段任务行不一致",
                stage_task_id=str(task["stage_task_id"]),
                operation="publish_intent",
                reason_code="fixed_metadata_conflict",
            )
        if payload["stage_task_id"] != f"{task['run_id']}:{task['stage']}":
            raise ResumeStoreError(
                "intent.stage_task_id 不是规范 {run_id}:{stage}",
                stage_task_id=str(task["stage_task_id"]),
                operation="publish_intent",
                reason_code="stage_task_identity_conflict",
            )

    def read_stage_task_presence(self, stage_task_id: str) -> Mapping[str, Any]:
        """只读返回目标 ``stage_task_id`` 在 ``stage_tasks``/墓碑表中的存在事实。"""
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            retired = self._tombstone_exists(connection, stage_task_id)
            row = connection.execute(
                "SELECT * FROM stage_tasks WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchone()
            return {
                "stage_task_id": stage_task_id,
                "exists": row is not None,
                "retired": retired,
                "task": None if row is None else dict(row),
                "delivery_status": None if row is None else str(row["delivery_status"]),
            }

    def preflight_publish_integrity(self, stage_task_id: str) -> Mapping[str, Any]:
        """发布/恢复/对账统一只读完整性预检（副本快照 ``PRAGMA quick_check``，原库零写零触）。

        - 直接以只读文件方式读取主库与 ``-wal`` 原始字节，写入一次性临时副本（临时目录位于
          系统临时区，检查后清理）；在副本上执行 SQLite 原生 ``PRAGMA quick_check``（包含全部
          B-tree 物理检查与全部 DDL CHECK 约束求值）与原始只读 SELECT；
        - 为什么不在原库路径开 ``mode=rw`` 或 ``mode=ro`` 连接跑 ``quick_check``：
          ① SQLite 3.54 实测在 ``mode=ro`` 下 ``quick_check`` 跳过表内 CHECK 约束求值恒报 ``ok``；
          ② 在原库路径开 ``mode=rw`` 连接，最后连接关闭时若库内有未 checkpoint 的 WAL 帧会触发
          自动 checkpoint 改写主库/WAL 字节；临时副本预检从根源上杜绝这两种副作用，保证原库
          ``.db``/``-wal``/``-shm`` 存在性与字节 100% 不变；
        - schema 版本不符抛 ``ResumeStoreError``（保留 ``version_unsupported`` 等原拒绝码）；
          物理 ``quick_check`` 失败抛 ``ResumeStoreCorruptionError(reason_code='store_corrupt')``；
        - 不跑冻结正文应用层 SHA 全库扫描（冻结 SHA/JSON 损坏属 R5 不可重建，应在物理 CHECK
          正常时落 ``unresolved``，不当作物理库损坏拒写）；
        - ``delivery_status`` 用原始 SQL 读字符串（不经枚举强转），非法字符串原样返回。
        """
        import time

        parse_stage_task_id(stage_task_id)
        db_path = self._path
        if not db_path.is_file():
            raise ResumeStoreError("续测 SQLite 库不存在", reason_code="store_not_found")
        wal_path = Path(f"{db_path}-wal")

        main_bytes = db_path.read_bytes()
        wal_bytes: bytes | None = None
        # 若并发写者正在提交 WAL 帧，做极短重读保证主库/WAL 配对一致（自身绝不写原库）。
        for _ in range(3):
            wal_bytes = wal_path.read_bytes() if wal_path.is_file() else None
            time.sleep(0.001)
            if (
                db_path.read_bytes() == main_bytes
                and (wal_path.read_bytes() if wal_path.is_file() else None) == wal_bytes
            ):
                break

        with tempfile.TemporaryDirectory(prefix="s41-publish-qc-") as tmp_dir:
            tmp_db = Path(tmp_dir) / "snapshot.sqlite3"
            tmp_db.write_bytes(main_bytes)
            if wal_bytes is not None:
                Path(f"{tmp_db}-wal").write_bytes(wal_bytes)
            try:
                with closing(
                    sqlite3.connect(str(tmp_db), isolation_level=None)
                ) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("BEGIN")
                    try:
                        resume_schema.ensure_read_compatible_resume_schema(connection)
                    except resume_schema.ResumeSchemaError as error:
                        raise ResumeStoreError(
                            str(error),
                            reason_code=getattr(error, "reason_code", None)
                            or "schema_version_unsupported",
                        ) from error
                    rows = connection.execute("PRAGMA quick_check").fetchall()
                    messages = [str(row[0]) for row in rows]
                    quick_check_ok = messages == ["ok"]
                    retired = self._tombstone_exists(connection, stage_task_id)
                    row = connection.execute(
                        "SELECT delivery_status FROM stage_tasks WHERE stage_task_id = ?",
                        (stage_task_id,),
                    ).fetchone()
                    delivery_status = (
                        None if row is None else str(row["delivery_status"])
                    )
                    return {
                        "quick_check_ok": quick_check_ok,
                        "quick_check_messages": tuple(messages),
                        "exists": row is not None,
                        "retired": retired,
                        "delivery_status": delivery_status,
                    }
            except ResumeStoreError:
                raise
            except sqlite3.Error as error:
                raise ResumeStoreCorruptionError(
                    f"续测 SQLite 库结构校验失败: {error}",
                    reason_code="store_corrupt",
                ) from error

    def read_publish_intents(
        self, stage_task_id: str
    ) -> tuple[Mapping[str, Any], ...]:
        """只读返回目标阶段任务自己的发布意图。"""
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? "
                "ORDER BY created_at, operation_id",
                (stage_task_id,),
            ).fetchall()
            return tuple(dict(row) for row in rows)

    def mark_publish_intent(
        self, stage_task_id: str, operation_id: str, *, status: str,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """只更新目标意图 ``status``/``reason``，不触碰任务交付状态与八列预计算值。"""
        self._ensure_writable()
        if status not in {"pending", "registered", "unresolved"}:
            raise ValueError("status 只能为 pending、registered 或 unresolved")
        if status == "unresolved" and (
            not isinstance(reason, str) or not reason.strip()
        ):
            raise ValueError("status=unresolved 时 reason 必须非空")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("reason 若提供则必须非空且非空白")
        parse_stage_task_id(stage_task_id)
        with self._transaction() as connection:
            self._ensure_integrity(
                connection, stage_task_id=stage_task_id, structural=True
            )
            self._active_stage_task_or_raise(
                connection, stage_task_id, operation="mark_publish_intent"
            )
            current = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                (stage_task_id, operation_id),
            ).fetchone()
            if current is None:
                raise ResumeStoreError(
                    "发布意图不存在",
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent",
                    reason_code="publish_intent_not_found",
                )
            stored_reason = reason.strip() if isinstance(reason, str) else None
            if status == "unresolved" and current["status"] != "unresolved":
                self._validate_publish_intent_plan_fields(
                    dict(current, status="unresolved", reason=stored_reason or current["reason"]),
                    require_full_plan=False,
                )
            if current["status"] == "unresolved" and status != "unresolved":
                raise ResumeStoreError(
                    "unresolved 发布意图不得回退为 pending/registered",
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent",
                    reason_code="publish_intent_unresolved_irreversible",
                )
            if status == "registered" and current["status"] != "registered":
                self._validate_publish_intent_plan_fields(
                    dict(current, status="registered", reason=stored_reason),
                    require_full_plan=True,
                )
            try:
                connection.execute(
                    "UPDATE publish_intents SET status = ?, reason = ?, updated_at = ? "
                    "WHERE stage_task_id = ? AND operation_id = ?",
                    (status, stored_reason, self._clock(), stage_task_id, operation_id),
                )
            except sqlite3.IntegrityError as error:
                raise ResumeStoreError(
                    f"发布意图状态更新违反约束: {error}",
                    stage_task_id=stage_task_id,
                    operation="mark_publish_intent",
                    reason_code="publish_intent_constraint_conflict",
                ) from error
            updated = connection.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id = ? AND operation_id = ?",
                (stage_task_id, operation_id),
            ).fetchone()
            return dict(updated)

    def _delivery_reason_for(
        self,
        request: DeliveryTransitionRequest,
        decision: DeliveryTransitionDecision,
    ) -> str | None:
        if decision.persisted_delivery_reason is not None:
            return decision.persisted_delivery_reason
        if request.target in (
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
        ):
            if isinstance(request.delivery_reason, str) and request.delivery_reason.strip():
                return request.delivery_reason.strip()
        return None

    def _persisted_measurement_complete(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> bool:
        """只用目标阶段持久数据验证测量完成，不信任调用方 ``facts``。

        完成证据必须同时满足 S1.1 冻结语义：当前进度轮次与唯一 completed、非保护
        正式结果轮次一致；当前轮完成标记覆盖冻结网格；已计入有效点数等于网格计划
        总数且与库内点行一致；不存在活动保护。库内已计入点还必须持有含本点实测值
        的非空正文（F1），仅 flags 为真不足以完成。

        驱放映射按 ``S2.3`` 授权协调增补独立复核持久化逐频点轮次/点事实：每频点
        最新相关轮自身必须完整有效且非保护、覆盖全部冻结目标输入且同轮存在有效
        raw probe，跨频点可跨轮；正文还必须满足驱放 canonical 业务字段、有限数值、
        身份一致、目标容差与同轮 raw 对照关系。不信任调用方传入的完成声明，也不
        复用当前轮进度计数替代跨轮事实。
        """
        task = self._require_task(connection, stage_task_id)
        stage = str(task["stage"])
        grid = self._grid_from_stage_row(task)
        progress = self._read_progress(connection, stage_task_id, task)
        markers_row = connection.execute(
            """
            SELECT * FROM completion_markers
            WHERE stage_task_id = ? AND scan_round = ?
            """,
            (stage_task_id, progress.scan_round),
        ).fetchone()
        if markers_row is None:
            return False
        markers = self._markers_from_row(
            stage_task_id, progress.scan_round, markers_row
        )
        rounds = self._read_rounds(connection, stage_task_id)
        protection = self._read_protection(connection, stage_task_id)
        if stage == STAGE_DRIVER_MAPPING:
            driver_points = self._persisted_driver_points(connection, stage_task_id)
            if driver_points is None:
                return False
            try:
                selected = select_driver_mapping_formal_rounds(
                    rounds, driver_points, grid
                )
                assessment = evaluate_measurement_completion(
                    markers=markers,
                    grid=grid,
                    progress=progress,
                    rounds=rounds,
                    protection=protection,
                    points=driver_points,
                )
            except (ResumeContractError, TypeError, ValueError, OverflowError):
                return False
            if not assessment.measurement_complete:
                return False
            if max(selected.values(), key=lambda item: item.scan_round).scan_round != progress.scan_round:
                return False
            return _driver_formal_point_relation_valid(
                selected, driver_points, grid
            )
        if stage == STAGE_AMPLIFIER:
            amplifier_points = self._persisted_amplifier_points(
                connection, stage_task_id
            )
            if amplifier_points is None or not amplifier_points:
                return False
            markers_by_round = self._markers_by_round(connection, stage_task_id)
            try:
                selected = select_amplifier_formal_rounds(
                    rounds,
                    amplifier_points,
                    grid,
                    markers_by_round=markers_by_round,
                    require_all_frequencies=True,
                    require_markers=True,
                    protection=protection,
                )
                assessment = evaluate_measurement_completion(
                    markers=markers,
                    grid=grid,
                    progress=progress,
                    rounds=rounds,
                    protection=protection,
                    points=amplifier_points,
                    amplifier_round_markers=tuple(markers_by_round.values()),
                )
            except (ResumeContractError, TypeError, ValueError, OverflowError):
                return False
            if not assessment.measurement_complete or not selected:
                return False
            return True
        point_rows = connection.execute(
            """
            SELECT point_kind, values_json FROM points
            WHERE stage_task_id = ? AND scan_round = ?
              AND valid = 1 AND complete = 1
            """,
            (stage_task_id, progress.scan_round),
        ).fetchall()
        # 只数“正文含本点实测值”的目标点：raw 行不参与目标计数；库内历史/损坏
        # 行即使 flags 为真，空映射、全 null 或非对象正文也不得满足完成守卫。
        actual_count = sum(
            1
            for row in point_rows
            if str(row["point_kind"]) == POINT_KIND_TARGET
            and _stored_values_have_measured_value(row["values_json"])
        )
        if actual_count != progress.committed_valid_points:
            return False
        try:
            assessment = evaluate_measurement_completion(
                markers=markers,
                grid=grid,
                progress=progress,
                rounds=rounds,
                protection=protection,
            )
            selected = select_formal_result_round(
                rounds, stage_task_id=stage_task_id
            )
        except ResumeContractError:
            return False
        if not assessment.measurement_complete:
            return False
        return selected.scan_round == progress.scan_round

    @staticmethod
    def _persisted_driver_points(
        connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[CommittedPoint, ...] | None:
        """从库内点行独立重建驱放映射有效测量点；正文不合约或损坏立即拒判。"""
        rows = connection.execute(
            """
            SELECT * FROM points
            WHERE stage_task_id = ? AND valid = 1 AND complete = 1
            ORDER BY scan_round, frequency_ghz, point_kind, source_key, target_key
            """,
            (stage_task_id,),
        ).fetchall()
        points: list[CommittedPoint] = []
        for row in rows:
            if not _stored_values_have_measured_value(row["values_json"]):
                return None
            try:
                values = _json_value(row["values_json"])
                identity = LogicalPointIdentity(
                    stage_task_id=stage_task_id,
                    measurement_type=str(row["measurement_type"]),
                    scan_round=int(row["scan_round"]),
                    frequency_ghz=_coerce_float(row["frequency_ghz"], "frequency_ghz"),
                    path=row["path"],
                    target_input_dbm=(
                        None
                        if row["target_input_dbm"] is None
                        else _coerce_float(row["target_input_dbm"], "target_input_dbm")
                    ),
                    power_dbm=(
                        None
                        if row["power_dbm"] is None
                        else _coerce_float(row["power_dbm"], "power_dbm")
                    ),
                    kind=str(row["point_kind"]),
                    source_power_dbm=(
                        None
                        if row["source_power_dbm"] is None
                        else _coerce_float(row["source_power_dbm"], "source_power_dbm")
                    ),
                )
                if not isinstance(values, dict):
                    return None
                _validate_driver_point_body(identity, values)
                points.append(
                    CommittedPoint(
                        point=identity,
                        values=values,
                        valid=True,
                        complete=True,
                    )
                )
            except (
                ResumeContractError,
                ResumeStoreError,
                TypeError,
                ValueError,
                OverflowError,
            ):
                return None
        return tuple(points)

    def _persist_unresolved_intent(
        self,
        connection: sqlite3.Connection,
        stage_task_id: str,
        decision: DeliveryTransitionDecision,
    ) -> None:
        now = self._clock()
        reason = decision.intent_reason or DELIVERY_CONFLICT_REASON
        task = self._require_task(connection, stage_task_id)
        connection.execute(
            """
            INSERT INTO publish_intents (
                stage_task_id, run_id, measurement_type, stage, created_at,
                schema_version, formal_status, operation_id, status, updated_at,
                measurement_id, result_path, staging_path, planned_sha256,
                size_bytes, source_rounds, source_rounds_digest, points_digest, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unresolved', ?, NULL, NULL, NULL,
                      NULL, NULL, NULL, NULL, NULL, ?)
            ON CONFLICT (stage_task_id, operation_id) DO UPDATE SET
                status = 'unresolved',
                reason = excluded.reason,
                updated_at = excluded.updated_at
            """,
            (
                stage_task_id,
                task["run_id"],
                task["measurement_type"],
                task["stage"],
                task["created_at"],
                task["formal_result_schema_version"],
                task["formal_result_status"],
                _DELIVERY_CONFLICT_INTENT_ID,
                now,
                reason,
            ),
        )

    # ------------------------------------------------------------------
    # 管理写入
    # ------------------------------------------------------------------

    def update_display_name(
        self, stage_task_id: str, display_name: str
    ) -> ResumeTaskSummary:
        """在写事务内守卫版本/完整性/墓碑/名称/交付态后仅更新目标 ``display_name``。

        命名仅允许交付态 ``TaskDeliveryStatus.MEASURING``（``stage_tasks`` 与
        ``delivery_states`` 镜像一致，属 S1.4c 计划工程定案）；非测量交付态、已墓碑
        身份、不存在身份、非法名称、版本漂移或完整性失败均抛 ``ResumeStoreError``
        并整体回滚，不改写尝试、点、进度、``publish_intents`` 或兄弟阶段行。
        """
        self._ensure_writable()
        operation = "update_display_name"
        try:
            parse_stage_task_id(stage_task_id)
        except ResumeContractError as error:
            raise ResumeStoreError(
                str(error),
                stage_task_id=str(stage_task_id),
                operation=operation,
                reason_code="invalid_stage_task_id",
            ) from error

        try:
            with self._transaction() as connection:
                self._require_current_schema_version(connection)
                self._ensure_integrity(connection, stage_task_id=stage_task_id)
                retired = connection.execute(
                    f"SELECT 1 FROM {resume_schema.RETIRED_STAGE_TASKS_TABLE} "
                    "WHERE stage_task_id = ?",
                    (stage_task_id,),
                ).fetchone()
                if retired is not None:
                    raise ResumeStoreError(
                        f"阶段任务身份已删除（存在墓碑），拒绝命名: {stage_task_id}",
                        stage_task_id=stage_task_id,
                        operation=operation,
                        reason_code="stage_task_id_retired",
                    )
                task = connection.execute(
                    "SELECT * FROM stage_tasks WHERE stage_task_id = ?",
                    (stage_task_id,),
                ).fetchone()
                if task is None:
                    raise ResumeStoreError(
                        f"阶段任务不存在: {stage_task_id}",
                        stage_task_id=stage_task_id,
                        operation=operation,
                        reason_code="stage_task_not_found",
                    )
                # 与 RenameResumeTaskRequest / ResumeTaskSummary 的 _require_text 对齐：
                # 非空 str、strip 后非空且无首尾空白（否则摘要 DTO 反序列化会抛错）。
                if (
                    not isinstance(display_name, str)
                    or not display_name.strip()
                    or display_name != display_name.strip()
                ):
                    raise ResumeStoreError(
                        "display_name 必须是非空且无首尾空白的字符串",
                        stage_task_id=stage_task_id,
                        operation=operation,
                        reason_code="invalid_display_name",
                    )
                delivery_row = connection.execute(
                    "SELECT delivery_status FROM delivery_states WHERE stage_task_id = ?",
                    (stage_task_id,),
                ).fetchone()
                task_delivery = str(task["delivery_status"])
                mirror_delivery = (
                    None if delivery_row is None else str(delivery_row["delivery_status"])
                )
                if (
                    task_delivery != TaskDeliveryStatus.MEASURING.value
                    or mirror_delivery != TaskDeliveryStatus.MEASURING.value
                ):
                    raise ResumeStoreError(
                        f"仅交付态为 {TaskDeliveryStatus.MEASURING.value} 的任务允许命名"
                        f"（当前 {task_delivery!r}/{mirror_delivery!r}）: {stage_task_id}",
                        stage_task_id=stage_task_id,
                        operation=operation,
                        reason_code="delivery_state_not_measuring",
                    )
                connection.execute(
                    "UPDATE stage_tasks SET display_name = ? WHERE stage_task_id = ?",
                    (display_name, stage_task_id),
                )
        except resume_schema.ResumeSchemaError as error:
            raise ResumeStoreError(
                str(error),
                stage_task_id=stage_task_id,
                operation=operation,
                reason_code=error.reason_code or "schema_version_unsupported",
            ) from error
        return self.read_summary(stage_task_id)

    def retire_unfinished_task(
        self,
        stage_task_id: str,
        *,
        reason_code: str = "unfinished_stage_retired",
    ) -> str:
        """单事务删除目标未完成阶段行并写入持久墓碑与审计摘要。

        返回新建或既有幂等墓碑的 ``delete_operation_id``；先查墓碑再读活动行，
        失败整体回滚，不改写尝试状态、不触碰兄弟阶段或容器文件。
        业务拒绝、SQLite 读写/提交故障、存档域内容损坏均只抛 ``ResumeStoreError``
        异常族且 ``reason_code`` 非空（域损坏为 ``ResumeStoreCorruptionError`` /
        ``store_corrupt``），不裸漏 ``sqlite3.Error``；已有 ``ResumeStoreError`` 原样抛出。
        """
        self._ensure_writable()
        operation = "retire_unfinished_task"
        try:
            run_id, stage = parse_stage_task_id(stage_task_id)
        except ResumeContractError as error:
            raise ResumeStoreError(
                str(error),
                stage_task_id=str(stage_task_id),
                operation=operation,
                reason_code="invalid_stage_task_id",
            ) from error
        if (
            not isinstance(reason_code, str)
            or not reason_code.strip()
            or reason_code != reason_code.strip()
        ):
            raise self._retire_error(
                "reason_code 必须是非空且无首尾空白的字符串",
                stage_task_id,
                "invalid_reason_code",
            )
        if not self._path.is_file():
            raise self._retire_error(
                f"续测 SQLite 库文件不存在，拒绝删除且不建库: {self._path}",
                stage_task_id,
                "stage_task_not_found",
            )
        tombstone_table = resume_schema.RETIRED_STAGE_TASKS_TABLE
        try:
            with self._transaction() as connection:
                self._require_current_schema_version(connection)
                required_tables = {
                    "stage_tasks",
                    "delivery_states",
                    "attempts",
                    "publish_intents",
                    tombstone_table,
                }
                missing_tables = required_tables - set(self._user_tables(connection))
                if missing_tables:
                    raise resume_schema.ResumeSchemaError(
                        f"续测 SQLite 库缺少必要表: {sorted(missing_tables)}",
                        reason_code="schema_tables_missing",
                    )
                try:
                    tombstone = connection.execute(
                        f"SELECT * FROM {tombstone_table} WHERE stage_task_id = ?",
                        (stage_task_id,),
                    ).fetchone()
                except sqlite3.Error as error:
                    converted = self._read_sqlite_error(error)
                    raise self._retire_error(
                        str(converted),
                        stage_task_id,
                        converted.reason_code or "store_read_error",
                    ) from error

                # 第一步：先查墓碑完成幂等/冲突分支，不读活动行守卫、不做完整性预检。
                if tombstone is not None:
                    self._validate_retired_tombstone(
                        tombstone,
                        run_id=run_id,
                        stage=stage,
                        stage_task_id=stage_task_id,
                    )
                    try:
                        active_exists = connection.execute(
                            "SELECT 1 FROM stage_tasks WHERE stage_task_id = ? LIMIT 1",
                            (stage_task_id,),
                        ).fetchone()
                    except sqlite3.Error as error:
                        converted = self._read_sqlite_error(error)
                        raise self._retire_error(
                            str(converted),
                            stage_task_id,
                            converted.reason_code or "store_read_error",
                        ) from error
                    if active_exists is not None:
                        raise self._retire_error(
                            "墓碑与活动阶段任务行并存冲突",
                            stage_task_id,
                            "tombstone_active_conflict",
                        )
                    return str(tombstone["delete_operation_id"])

                # 第二步：仅墓碑不存在时才读活动行并执行删除守卫。
                try:
                    active_row = connection.execute(
                        "SELECT * FROM stage_tasks WHERE stage_task_id = ?",
                        (stage_task_id,),
                    ).fetchone()
                except sqlite3.Error as error:
                    converted = self._read_sqlite_error(error)
                    raise self._retire_error(
                        str(converted),
                        stage_task_id,
                        converted.reason_code or "store_read_error",
                    ) from error
                if active_row is None:
                    raise self._retire_error(
                        f"阶段任务不存在: {stage_task_id}",
                        stage_task_id,
                        "stage_task_not_found",
                    )
                if (
                    self._row_field(active_row, "stage_task_id") != stage_task_id
                    or self._row_field(active_row, "run_id") != run_id
                    or self._row_field(active_row, "stage") != stage
                    or f"{active_row['run_id']}:{active_row['stage']}" != stage_task_id
                ):
                    raise self._retire_error(
                        "阶段任务行身份与请求不一致",
                        stage_task_id,
                        "tombstone_identity_conflict",
                    )
                try:
                    self._ensure_integrity(connection, stage_task_id=stage_task_id)
                    self._require_current_schema_version(connection)
                    self._guard_retire_eligibility(connection, active_row)
                except resume_schema.ResumeSchemaError as error:
                    raise self._retire_error(
                        str(error), stage_task_id, "schema_version_unsupported"
                    ) from error
                except sqlite3.Error as error:
                    converted = self._read_sqlite_error(error)
                    raise self._retire_error(
                        str(converted),
                        stage_task_id,
                        converted.reason_code or "store_read_error",
                    ) from error
                except (
                    ResumeContractError,
                    TypeError,
                    KeyError,
                    ValueError,
                    OverflowError,
                ) as error:
                    # SQL CHECK 仅约束长度/基础类型的域非法 JSON/字段内容视为存档损坏，
                    # 统一归一为 ResumeStoreError 族（损坏优先 ResumeStoreCorruptionError），
                    # 非空原因码 store_corrupt，保留原始原因链且整体回滚、现场原样留存。
                    raise ResumeStoreCorruptionError(
                        f"目标阶段存档内容损坏，拒绝删除: {error}",
                        stage_task_id=stage_task_id,
                        operation=operation,
                        reason_code="store_corrupt",
                    ) from error

                counts_before: dict[str, int] = {}
                for table in TASK_SCOPED_TABLES:
                    before_row = connection.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                        (stage_task_id,),
                    ).fetchone()
                    counts_before[table] = int(before_row[0])

                delete_operation_id = uuid4().hex
                retired_at = self._clock()
                original_created_at = str(active_row["created_at"])
                delivery_status = str(active_row["delivery_status"])
                deleted_counts: dict[str, int] = {}
                child_tables = [t for t in TASK_SCOPED_TABLES if t != "stage_tasks"]
                for table in child_tables:
                    cursor = connection.execute(
                        f"DELETE FROM {table} WHERE stage_task_id = ?",
                        (stage_task_id,),
                    )
                    deleted = int(cursor.rowcount)
                    if deleted != counts_before[table]:
                        raise self._retire_error(
                            f"子表 {table} 删除行数与删前计数不一致: {deleted} != {counts_before[table]}",
                            stage_task_id,
                            "delete_rowcount_mismatch",
                        )
                    deleted_counts[table] = deleted

                cursor = connection.execute(
                    "DELETE FROM stage_tasks WHERE stage_task_id = ?",
                    (stage_task_id,),
                )
                stage_deleted = int(cursor.rowcount)
                if stage_deleted != counts_before["stage_tasks"]:
                    raise self._retire_error(
                        "stage_tasks 删除行数与删前计数不一致",
                        stage_task_id,
                        "delete_rowcount_mismatch",
                    )
                deleted_counts["stage_tasks"] = stage_deleted
                ordered_deleted_counts = {
                    table: deleted_counts[table] for table in TASK_SCOPED_TABLES
                }

                digest = self._compute_audit_digest(
                    stage_task_id=stage_task_id,
                    run_id=run_id,
                    stage=stage,
                    measurement_type=str(active_row["measurement_type"]),
                    formal_result_schema_version=str(
                        active_row["formal_result_schema_version"]
                    ),
                    original_created_at=original_created_at,
                    delivery_status=delivery_status,
                    retired_at=retired_at,
                    delete_operation_id=delete_operation_id,
                    reason_code=reason_code,
                    deleted_row_counts=ordered_deleted_counts,
                )
                connection.execute(
                    f"""
                    INSERT INTO {tombstone_table} (
                        stage_task_id, run_id, stage, original_created_at,
                        retired_at, delete_operation_id, reason_code, audit_digest
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stage_task_id,
                        run_id,
                        stage,
                        original_created_at,
                        retired_at,
                        delete_operation_id,
                        reason_code,
                        digest,
                    ),
                )
                self._verify_retire_postconditions(
                    connection, tombstone_table, stage_task_id
                )
                return delete_operation_id
        except ResumeStoreError as error:
            # 已存在的端口异常族（含各业务守卫 reason_code）原样重抛，保留原对象、
            # traceback 与既有 __cause__ 链；仅对缺失 reason_code 的内部异常补齐非空原因码。
            if isinstance(error.reason_code, str) and error.reason_code.strip():
                raise
            if isinstance(error, ResumeStoreCorruptionError):
                raise ResumeStoreCorruptionError(
                    str(error),
                    stage_task_id=stage_task_id,
                    operation=operation,
                    reason_code="store_corrupt",
                ) from error
            raise self._retire_error(
                str(error), stage_task_id, "store_read_error"
            ) from error
        except resume_schema.ResumeSchemaError as error:
            raise ResumeStoreError(
                str(error),
                stage_task_id=stage_task_id,
                operation="retire_unfinished_task",
                reason_code="schema_version_unsupported",
            ) from error
        except sqlite3.Error as error:
            # 覆盖 _transaction() 预检/BEGIN IMMEDIATE、事务体内 SQL、提交与回滚全程；
            # 事务已由 _transaction() 回滚后统一转换为带非空 reason_code 的 ResumeStoreError 族。
            converted = self._read_sqlite_error(error)
            raise self._retire_error(
                str(converted),
                stage_task_id,
                converted.reason_code or "store_read_error",
            ) from error
        except (
            ResumeContractError,
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
        ) as error:
            # 事务后段（如提交前墓碑/后条件复核）若仍出现域损坏解析异常，同样在回滚后归入损坏族。
            raise ResumeStoreCorruptionError(
                f"目标阶段存档内容损坏，拒绝删除: {error}",
                stage_task_id=stage_task_id,
                operation=operation,
                reason_code="store_corrupt",
            ) from error
        except RuntimeError as error:
            # 事务体内非端口 RuntimeError（如时钟/内部运行时故障）同样在回滚后归入端口异常族。
            raise self._retire_error(
                f"续测删除事务运行期失败: {error}",
                stage_task_id,
                "store_write_error",
            ) from error

    @staticmethod
    def _row_field(row: Any, key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return None

    def _validate_retired_tombstone(
        self,
        tombstone: Any,
        *,
        run_id: str,
        stage: str,
        stage_task_id: str,
    ) -> None:
        digest = self._row_field(tombstone, "audit_digest")
        non_empty_fields_ok = all(
            isinstance(self._row_field(tombstone, name), str)
            and bool(str(self._row_field(tombstone, name)).strip())
            for name in (
                "original_created_at",
                "retired_at",
                "delete_operation_id",
                "reason_code",
            )
        )
        fields_ok = (
            self._row_field(tombstone, "run_id") == run_id
            and self._row_field(tombstone, "stage") == stage
            and self._row_field(tombstone, "stage_task_id") == stage_task_id
            and f"{self._row_field(tombstone, 'run_id')}:{self._row_field(tombstone, 'stage')}"
            == stage_task_id
            and non_empty_fields_ok
            and isinstance(digest, str)
            and len(digest) == 64
            and all(char in "0123456789abcdef" for char in digest)
        )
        if not fields_ok:
            raise self._retire_error(
                "墓碑身份字段缺失、摘要格式非法或与请求不一致",
                stage_task_id,
                "tombstone_identity_conflict",
            )

    def _verify_retire_postconditions(
        self,
        connection: sqlite3.Connection,
        tombstone_table: str,
        stage_task_id: str,
    ) -> None:
        """提交前确认目标在 12 张任务表计数均为 0 且墓碑恰好 1 行。"""
        for table in TASK_SCOPED_TABLES:
            remaining = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                    (stage_task_id,),
                ).fetchone()[0]
            )
            if remaining != 0:
                raise self._retire_error(
                    f"提交前目标在 {table} 仍有残留行: {remaining}",
                    stage_task_id,
                    "retire_postcondition_failed",
                )
        tombstone_count = int(
            connection.execute(
                f"SELECT COUNT(*) FROM {tombstone_table} WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchone()[0]
        )
        if tombstone_count != 1:
            raise self._retire_error(
                f"提交前目标墓碑行数应为 1，实际为 {tombstone_count}",
                stage_task_id,
                "retire_postcondition_failed",
            )

    @staticmethod
    def _retire_error(
        message: str, stage_task_id: str, reason_code: str
    ) -> ResumeStoreError:
        return ResumeStoreError(
            message,
            stage_task_id=stage_task_id,
            operation="retire_unfinished_task",
            reason_code=reason_code,
        )

    def _guard_retire_eligibility(
        self, connection: sqlite3.Connection, task_row: Any
    ) -> None:
        """删除资格守卫：镜像一致 MEASURING + 无 ACTIVE + 未完成 + 无 publish_intents。"""
        stage_task_id = str(task_row["stage_task_id"])
        delivery_row = connection.execute(
            "SELECT delivery_status FROM delivery_states WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchone()
        task_delivery = str(task_row["delivery_status"])
        mirror_delivery = None if delivery_row is None else str(delivery_row["delivery_status"])
        if delivery_row is None or task_delivery != mirror_delivery:
            raise self._retire_error(
                f"stage_tasks 与 delivery_states 交付状态镜像不一致: {task_delivery!r}/{mirror_delivery!r}",
                stage_task_id,
                "delivery_state_conflict",
            )
        if task_delivery != TaskDeliveryStatus.MEASURING.value:
            raise self._retire_error(
                f"交付状态非 {TaskDeliveryStatus.MEASURING.value}: {task_delivery!r}",
                stage_task_id,
                "delivery_state_not_measuring",
            )
        active_attempt = connection.execute(
            "SELECT 1 FROM attempts WHERE stage_task_id = ? AND outcome = 'active' LIMIT 1",
            (stage_task_id,),
        ).fetchone()
        if active_attempt is not None:
            raise self._retire_error(
                "存在未核清 ACTIVE 尝试，须先由合法测量租约持有者独立重整后再删",
                stage_task_id,
                "active_attempt_unresolved",
            )
        latest_attempt = connection.execute(
            "SELECT outcome FROM attempts WHERE stage_task_id = ? "
            "ORDER BY attempt_id DESC LIMIT 1",
            (stage_task_id,),
        ).fetchone()
        latest_completed = (
            latest_attempt is not None
            and str(latest_attempt["outcome"]) == AttemptOutcome.COMPLETED.value
        )
        persisted_complete = self._persisted_measurement_complete(
            connection, stage_task_id
        )
        if latest_completed or persisted_complete:
            raise self._retire_error(
                "目标阶段已满足测量完成事实或最新尝试已完成，禁止从未完成测量入口删除",
                stage_task_id,
                "measurement_already_complete",
            )
        # 不按 ResumeLifecycleState 的 STOPPED/INTERRUPTED/PROTECTION_BLOCKED 拒删。
        intent_row = connection.execute(
            "SELECT COUNT(*) FROM publish_intents WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchone()
        if int(intent_row[0]) != 0:
            raise self._retire_error(
                f"存在 {intent_row[0]} 行发布意图记录，拒绝删除未完成阶段任务",
                stage_task_id,
                "publish_intent_exists",
            )

    @staticmethod
    def _compute_audit_digest(
        *,
        stage_task_id: str,
        run_id: str,
        stage: str,
        measurement_type: str,
        formal_result_schema_version: str,
        original_created_at: str,
        delivery_status: str,
        retired_at: str,
        delete_operation_id: str,
        reason_code: str,
        deleted_row_counts: Mapping[str, int],
    ) -> str:
        payload = {
            "stage_task_id": stage_task_id,
            "run_id": run_id,
            "stage": stage,
            "measurement_type": measurement_type,
            "formal_result_schema_version": formal_result_schema_version,
            "original_created_at": original_created_at,
            "delivery_status": delivery_status,
            "retired_at": retired_at,
            "delete_operation_id": delete_operation_id,
            "reason_code": reason_code,
            "deleted_row_counts": dict(deleted_row_counts),
        }
        return sha256_bytes(canonical_json_bytes(payload))

    # ------------------------------------------------------------------
    # 只读入口
    # ------------------------------------------------------------------

    def list_tasks(self) -> tuple[ResumeTaskSummary, ...]:
        if not self.available:
            return ()
        with self._read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM stage_tasks ORDER BY created_at, stage_task_id"
            ).fetchall()
            return tuple(self._build_summary(connection, row) for row in rows)

    def load_task(self, stage_task_id: str) -> ResumeTaskDetail:
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            row = self._require_task(connection, stage_task_id)
            summary = self._build_summary(connection, row)
            return ResumeTaskDetail(
                summary=summary,
                frozen_documents=self._read_frozen_references(connection, stage_task_id),
                rounds=self._read_rounds(connection, stage_task_id),
                attempts=self._read_attempts(connection, stage_task_id),
                recoveries=self._read_recoveries(connection, stage_task_id),
                points=self._read_points(connection, stage_task_id),
            )

    def read_summary(self, stage_task_id: str) -> ResumeTaskSummary:
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            return self._build_summary(connection, self._require_task(connection, stage_task_id))

    def read_progress(self, stage_task_id: str) -> ProgressSnapshot:
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            task = self._require_task(connection, stage_task_id)
            return self._read_progress(connection, stage_task_id, task)

    def read_formal_result_round(
        self, stage_task_id: str, *, frequency_ghz: float | None = None
    ) -> ScanRound:
        if frequency_ghz is not None:
            _run_id, freq_stage = parse_stage_task_id(stage_task_id)
            if freq_stage == STAGE_AMPLIFIER:
                selected = self.read_formal_result_rounds(stage_task_id)
                for freq, item in selected.items():
                    if abs(float(freq) - float(frequency_ghz)) <= 1e-9:
                        return item
                raise ResumeStoreError(
                    f"频点 {frequency_ghz} 不在主功放正式结果选轮内",
                    stage_task_id=stage_task_id,
                    operation="read_formal_result_round",
                )
        return self._read_formal_result_round_default(stage_task_id)

    def _read_formal_result_round_default(self, stage_task_id: str) -> ScanRound:
        parse_stage_task_id(stage_task_id)
        _run_id, stage = parse_stage_task_id(stage_task_id)
        if stage == STAGE_AMPLIFIER:
            return max(
                self.read_formal_result_rounds(stage_task_id).values(),
                key=lambda item: item.scan_round,
            )
        if stage == STAGE_DRIVER_MAPPING:
            with self._read_connection() as connection:
                task = self._require_task(connection, stage_task_id)
                grid = self._grid_from_stage_row(task)
                rounds = self._read_rounds(connection, stage_task_id)
                points = self._persisted_driver_points(connection, stage_task_id)
                if points is None:
                    raise ResumeStoreError(
                        "驱放映射持久点正文不合约，无法读取正式结果轮次",
                        stage_task_id=stage_task_id,
                        operation="read_formal_result_round",
                    )
                try:
                    selected = select_driver_mapping_formal_rounds(
                        rounds, points, grid
                    )
                except ResumeContractError as error:
                    raise ResumeStoreError(
                        str(error),
                        stage_task_id=stage_task_id,
                        operation="read_formal_result_round",
                    ) from error
                if not _driver_formal_point_relation_valid(selected, points, grid):
                    raise ResumeStoreError(
                        "驱放映射目标命中与同轮原始探测对照不合格，无法读取正式结果轮次",
                        stage_task_id=stage_task_id,
                        operation="read_formal_result_round",
                    )
                return max(selected.values(), key=lambda item: item.scan_round)
        rounds = self._read_rounds_for(stage_task_id)
        try:
            return select_formal_result_round(rounds, stage_task_id=stage_task_id)
        except ResumeContractError as error:
            raise ResumeStoreError(
                str(error), stage_task_id=stage_task_id, operation="read_formal_result_round"
            ) from error

    def read_completion_markers(
        self, stage_task_id: str
    ) -> dict[int, CompletionMarkers]:
        """按扫描轮次只读查询持久完成标记（供存储测试/审计使用；应用服务不依赖此扩展方法）。"""
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            self._require_task(connection, stage_task_id)
            return self._markers_by_round(connection, stage_task_id)

    def read_formal_result_rounds(
        self, stage_task_id: str
    ) -> dict[float, ScanRound]:
        """主功放逐频点正式曲线来源轮次；覆盖全部冻结频点且无活动保护时返回。

        每个频点取最新已完成、非保护且经点/标记复核闭合的扫描轮次；同一频点
        的正式曲线只使用该轮次的点。存在未闭合频点或活动保护时抛
        :class:`ResumeStoreError`。
        """
        parse_stage_task_id(stage_task_id)
        with self._read_connection() as connection:
            task = self._require_task(connection, stage_task_id)
            grid = self._grid_from_stage_row(task)
            if grid.stage != STAGE_AMPLIFIER:
                raise ResumeStoreError(
                    "read_formal_result_rounds 只适用于 amplifier 阶段",
                    stage_task_id=stage_task_id,
                    operation="read_formal_result_rounds",
                )
            rounds = self._read_rounds(connection, stage_task_id)
            protection = self._read_protection(connection, stage_task_id)
            points = self._persisted_amplifier_points(connection, stage_task_id)
            if points is None:
                raise ResumeStoreError(
                    "主功放持久点正文不合约，无法读取正式结果轮次",
                    stage_task_id=stage_task_id,
                    operation="read_formal_result_rounds",
                )
            try:
                return select_amplifier_formal_rounds(
                    rounds,
                    points,
                    grid,
                    markers_by_round=self._markers_by_round(
                        connection, stage_task_id
                    ),
                    require_all_frequencies=True,
                    require_markers=True,
                    protection=protection,
                )
            except ResumeContractError as error:
                raise ResumeStoreError(
                    str(error),
                    stage_task_id=stage_task_id,
                    operation="read_formal_result_rounds",
                ) from error

    def read_frozen_document(
        self, stage_task_id: str, kind: FrozenDocumentKind
    ) -> FrozenDocument:
        parse_stage_task_id(stage_task_id)
        if not isinstance(kind, FrozenDocumentKind):
            raise TypeError("kind 必须是 FrozenDocumentKind")
        with self._read_connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM frozen_documents
                WHERE stage_task_id = ? AND kind = ?
                """,
                (stage_task_id, kind.value),
            ).fetchone()
            if row is None:
                raise ResumeStoreError(
                    f"阶段任务缺少冻结文档 {kind.value}",
                    stage_task_id=stage_task_id,
                )
            body = row["body"]
            if not isinstance(body, (bytes, bytearray)):
                raise ResumeStoreCorruptionError(
                    "冻结正文不是二进制数据", stage_task_id=stage_task_id
                )
            body_bytes = bytes(body)
            if (
                len(body_bytes) != int(row["byte_size"])
                or sha256_bytes(body_bytes) != str(row["sha256"])
            ):
                raise ResumeStoreCorruptionError(
                    f"冻结正文 {kind.value} 的 SHA-256 校验失败",
                    stage_task_id=stage_task_id,
                )
            return FrozenDocument(
                stage_task_id=stage_task_id,
                kind=kind,
                schema_version=str(row["schema_version"]),
                body=body_bytes,
                source_path=row["source_path"],
            )

    def _read_rounds_for(self, stage_task_id: str) -> tuple[ScanRound, ...]:
        with self._read_connection() as connection:
            return self._read_rounds(connection, stage_task_id)

    # ------------------------------------------------------------------
    # 行到 DTO 的重建
    # ------------------------------------------------------------------

    def _build_summary(self, connection: sqlite3.Connection, row: Any) -> ResumeTaskSummary:
        stage_task_id = str(row["stage_task_id"])
        identity = StageTaskIdentity(
            stage_task_id=stage_task_id,
            run_id=str(row["run_id"]),
            stage=str(row["stage"]),
            measurement_type=str(row["measurement_type"]),
            formal_result_schema_version=str(row["formal_result_schema_version"]),
        )
        if row["formal_result_status"] != FORMAL_RESULT_STATUS_COMPLETED:
            raise ResumeStoreCorruptionError(
                "正式结果状态必须固定为 completed", stage_task_id=stage_task_id
            )
        created_at = validate_utc_timestamp(str(row["created_at"]), "created_at")
        delivery_status = TaskDeliveryStatus(row["delivery_status"])
        progress = self._read_progress(connection, stage_task_id, row)
        references = self._read_frozen_references(connection, stage_task_id)
        config_reference = next(
            (item for item in references if item.kind is FrozenDocumentKind.CONFIG),
            None,
        )
        if config_reference is None:
            raise ResumeStoreCorruptionError(
                "阶段任务缺少冻结配置正文引用", stage_task_id=stage_task_id
            )
        calibration_reference = next(
            (item for item in references if item.kind is FrozenDocumentKind.CALIBRATION),
            None,
        )
        attempts = self._read_attempts(connection, stage_task_id)
        resume_state = self._resume_state(connection, stage_task_id, attempts)
        return ResumeTaskSummary(
            identity=identity,
            created_at=created_at,
            display_name=row["display_name"],
            delivery_status=delivery_status,
            resume_state=resume_state,
            progress=progress,
            last_interruption=self._last_interruption(connection, stage_task_id),
            protection=self._read_protection(connection, stage_task_id),
            frozen_config_sha256=config_reference.sha256,
            frozen_calibration_sha256=(
                None if calibration_reference is None else calibration_reference.sha256
            ),
        )

    def _last_interruption(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> InterruptionRecord | None:
        row = connection.execute(
            """
            SELECT * FROM interruptions WHERE stage_task_id = ?
            ORDER BY attempt_id DESC LIMIT 1
            """,
            (stage_task_id,),
        ).fetchone()
        return self._interruption_from_row(stage_task_id, row)

    def _resume_state(
        self,
        connection: sqlite3.Connection,
        stage_task_id: str,
        attempts: tuple[AttemptRecord, ...],
    ) -> ResumeLifecycleState:
        protection = self._read_protection(connection, stage_task_id)
        if protection is not None and protection.blocks_resume:
            return ResumeLifecycleState.PROTECTION_BLOCKED
        if not attempts:
            return ResumeLifecycleState.MEASURING
        latest = attempts[-1].outcome
        if latest is AttemptOutcome.ACTIVE:
            return ResumeLifecycleState.MEASURING
        if latest is AttemptOutcome.STOPPED:
            return ResumeLifecycleState.STOPPED
        if latest is AttemptOutcome.INTERRUPTED:
            return ResumeLifecycleState.INTERRUPTED
        if latest is AttemptOutcome.PROTECTION_ABORTED:
            return ResumeLifecycleState.PROTECTION_BLOCKED
        return ResumeLifecycleState.MEASUREMENT_COMPLETE

    def _read_progress(
        self,
        connection: sqlite3.Connection,
        stage_task_id: str,
        task_row: Any,
        *,
        _union_progress: tuple[int, tuple[float, ...]] | None = None,
    ) -> ProgressSnapshot:
        row = connection.execute(
            "SELECT * FROM progress_snapshots WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchone()
        if row is None:
            raise ResumeStoreCorruptionError(
                "阶段任务缺少进度行", stage_task_id=stage_task_id
            )
        grid = self._grid_from_stage_row(task_row)
        if int(row["planned_points_total"]) != grid.planned_points_total:
            raise ResumeStoreCorruptionError(
                "进度计划总数与冻结网格不一致", stage_task_id=stage_task_id
            )
        scan_round = int(row["scan_round"])
        markers_row = connection.execute(
            """
            SELECT * FROM completion_markers
            WHERE stage_task_id = ? AND scan_round = ?
            """,
            (stage_task_id, scan_round),
        ).fetchone()
        if markers_row is None:
            raise ResumeStoreCorruptionError(
                "阶段任务缺少完成标记行", stage_task_id=stage_task_id
            )
        markers = self._markers_from_row(stage_task_id, scan_round, markers_row)
        last_point = None
        if row["last_scan_round"] is not None:
            last_point = self._point_from_progress(task_row, row)
        last_committed = (
            None
            if last_point is None
            else RecoveryPosition(
                stage_task_id=stage_task_id,
                scan_round=last_point.scan_round,
                point=last_point,
                valid_points=int(row["committed_valid_points"]),
            )
        )
        if str(task_row["stage"]) == STAGE_AMPLIFIER:
            if _union_progress is not None:
                count, valid_frequencies = _union_progress
            else:
                count, valid_frequencies = self._amplifier_union_progress(
                    connection, task_row, stage_task_id=stage_task_id, grid=grid
                )
            if last_point is not None:
                last_committed = RecoveryPosition(
                    stage_task_id=stage_task_id,
                    scan_round=last_point.scan_round,
                    point=last_point,
                    valid_points=count,
                )
            return ProgressSnapshot(
                stage_task_id=stage_task_id,
                scan_round=scan_round,
                planned_points_total=int(row["planned_points_total"]),
                committed_valid_points=count,
                markers=markers,
                last_committed=last_committed,
                valid_frequencies=valid_frequencies,
            )
        valid_frequencies = self._valid_frequencies_for_round(
            connection,
            task_row,
            stage_task_id=stage_task_id,
            scan_round=scan_round,
        )
        return ProgressSnapshot(
            stage_task_id=stage_task_id,
            scan_round=scan_round,
            planned_points_total=int(row["planned_points_total"]),
            committed_valid_points=int(row["committed_valid_points"]),
            markers=markers,
            last_committed=last_committed,
            valid_frequencies=valid_frequencies,
        )

    def _markers_from_row(
        self, stage_task_id: str, scan_round: int, row: Any
    ) -> CompletionMarkers:
        paths = tuple(_json_value(row["completed_paths_json"]))
        path_frequencies = tuple(
            tuple(item) for item in _json_value(row["completed_path_frequencies_json"])
        )
        frequencies = tuple(_json_value(row["completed_frequencies_json"]))
        target_points = tuple(
            tuple(item) for item in _json_value(row["completed_target_points_json"])
        )
        return CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=scan_round,
            completed_paths=paths,
            completed_path_frequencies=path_frequencies,
            completed_frequencies=frequencies,
            completed_target_points=target_points,
        )

    def _grid_from_stage_row(self, task_row: Any) -> PlannedMeasurementGrid:
        stage_task_id = str(task_row["stage_task_id"])
        stage = str(task_row["stage"])
        frequencies = tuple(
            _coerce_float(item, "planned_frequency")
            for item in _json_value(task_row["planned_frequencies_json"])
        )
        paths = tuple(
            str(item) for item in _json_value(task_row["planned_paths_json"])
        )
        target_inputs = tuple(
            _coerce_float(item, "planned_target_input")
            for item in _json_value(task_row["planned_target_inputs_json"])
        )
        power_points = tuple(
            _coerce_float(item, "planned_power_point")
            for item in _json_value(task_row["planned_power_points_json"])
        )
        grid = PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=frequencies,
            paths=paths,
            power_points_dbm=power_points,
            target_inputs_dbm=target_inputs,
        )
        stored_total = int(task_row["planned_points_total"])
        if stored_total != grid.planned_points_total:
            raise ResumeStoreCorruptionError(
                "冻结网格计划总数与重新计算值不一致", stage_task_id=stage_task_id
            )
        return grid

    def _point_from_progress(self, task_row: Any, row: Any) -> LogicalPointIdentity:
        return LogicalPointIdentity(
            stage_task_id=str(task_row["stage_task_id"]),
            measurement_type=str(task_row["measurement_type"]),
            scan_round=int(row["last_scan_round"]),
            frequency_ghz=_coerce_float(row["last_frequency_ghz"], "last_frequency_ghz"),
            path=row["last_path"],
            target_input_dbm=(
                None
                if row["last_target_input_dbm"] is None
                else _coerce_float(row["last_target_input_dbm"], "last_target_input_dbm")
            ),
            power_dbm=(
                None
                if row["last_power_dbm"] is None
                else _coerce_float(row["last_power_dbm"], "last_power_dbm")
            ),
            kind=str(row["last_point_kind"]),
            source_power_dbm=(
                None
                if row["last_source_power_dbm"] is None
                else _coerce_float(row["last_source_power_dbm"], "last_source_power_dbm")
            ),
        )

    def _read_frozen_references(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[FrozenDocumentReference, ...]:
        rows = connection.execute(
            """
            SELECT * FROM frozen_documents WHERE stage_task_id = ?
            ORDER BY kind
            """,
            (stage_task_id,),
        ).fetchall()
        return tuple(
            FrozenDocumentReference(
                stage_task_id=stage_task_id,
                kind=FrozenDocumentKind(row["kind"]),
                sha256=str(row["sha256"]),
                schema_version=str(row["schema_version"]),
                source_path=row["source_path"],
                byte_size=int(row["byte_size"]),
            )
            for row in rows
        )

    def _read_rounds(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[ScanRound, ...]:
        rows = connection.execute(
            "SELECT * FROM scan_rounds WHERE stage_task_id = ? ORDER BY scan_round",
            (stage_task_id,),
        ).fetchall()
        return tuple(
            ScanRound(
                stage_task_id=stage_task_id,
                scan_round=int(row["scan_round"]),
                status=ScanRoundStatus(row["status"]),
                started_at=str(row["started_at"]),
                ended_at=row["ended_at"],
                protection_triggered=_coerce_bool(
                    row["protection_triggered"], "protection_triggered"
                ),
            )
            for row in rows
        )

    def _read_attempts(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[AttemptRecord, ...]:
        rows = connection.execute(
            "SELECT * FROM attempts WHERE stage_task_id = ? ORDER BY attempt_id",
            (stage_task_id,),
        ).fetchall()
        interruptions = {
            int(row["attempt_id"]): row
            for row in connection.execute(
                "SELECT * FROM interruptions WHERE stage_task_id = ?",
                (stage_task_id,),
            ).fetchall()
        }
        return tuple(
            AttemptRecord(
                stage_task_id=stage_task_id,
                attempt_id=int(row["attempt_id"]),
                started_at=str(row["started_at"]),
                ended_at=row["ended_at"],
                outcome=AttemptOutcome(row["outcome"]),
                interruption=self._interruption_from_row(
                    stage_task_id, interruptions.get(int(row["attempt_id"]))
                ),
            )
            for row in rows
        )

    def _interruption_from_row(
        self, stage_task_id: str, row: Any
    ) -> InterruptionRecord | None:
        if row is None:
            return None
        recovery = None
        if row["recovery_position_json"] is not None:
            recovery = self._position_from_dict(
                stage_task_id, _json_value(row["recovery_position_json"])
            )
        return InterruptionRecord(
            stage_task_id=stage_task_id,
            attempt_id=int(row["attempt_id"]),
            started_at=str(row["started_at"]),
            interrupted_at=row["interrupted_at"],
            time_known=_coerce_bool(row["time_known"], "time_known"),
            reason_known=_coerce_bool(row["reason_known"], "reason_known"),
            kind=None if row["kind"] is None else InterruptionKind(row["kind"]),
            abnormal=_coerce_bool(row["abnormal"], "abnormal"),
            recovery_position=recovery,
        )

    def _read_recoveries(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[RecoveryRecord, ...]:
        rows = connection.execute(
            "SELECT * FROM recoveries WHERE stage_task_id = ? ORDER BY attempt_id",
            (stage_task_id,),
        ).fetchall()
        return tuple(
            RecoveryRecord(
                stage_task_id=stage_task_id,
                attempt_id=int(row["attempt_id"]),
                resumed_at=str(row["resumed_at"]),
                start_position=self._start_position_from_dict(
                    stage_task_id, _json_value(row["start_position_json"])
                ),
                explicit_continue=_coerce_bool(
                    row["explicit_continue"], "explicit_continue"
                ),
                safety_check_id=str(row["safety_check_id"]),
                protection_rescan=_coerce_bool(
                    row["protection_rescan"], "protection_rescan"
                ),
            )
            for row in rows
        )

    def _read_points(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> tuple[CommittedPoint, ...]:
        rows = connection.execute(
            """
            SELECT * FROM points WHERE stage_task_id = ?
            ORDER BY scan_round, frequency_ghz, path_key, target_key, power_key,
                point_kind, source_key
            """,
            (stage_task_id,),
        ).fetchall()
        for row in rows:
            decoded_values = _json_value(row["values_json"])
            if not isinstance(decoded_values, Mapping):
                raise ResumeStoreError(
                    "存储的点 values_json 必须是 JSON 对象",
                    stage_task_id=stage_task_id,
                    reason_code="point_json_corrupt",
                )
        return tuple(
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=stage_task_id,
                    measurement_type=str(row["measurement_type"]),
                    scan_round=int(row["scan_round"]),
                    frequency_ghz=_coerce_float(row["frequency_ghz"], "frequency_ghz"),
                    path=row["path"],
                    target_input_dbm=(
                        None
                        if row["target_input_dbm"] is None
                        else _coerce_float(row["target_input_dbm"], "target_input_dbm")
                    ),
                    power_dbm=(
                        None
                        if row["power_dbm"] is None
                        else _coerce_float(row["power_dbm"], "power_dbm")
                    ),
                    kind=str(row["point_kind"]),
                    source_power_dbm=(
                        None
                        if row["source_power_dbm"] is None
                        else _coerce_float(row["source_power_dbm"], "source_power_dbm")
                    ),
                ),
                values=_json_value(row["values_json"]),
                valid=_coerce_bool(row["valid"], "valid"),
                complete=_coerce_bool(row["complete"], "complete"),
            )
            for row in rows
        )

    def _read_protection(
        self, connection: sqlite3.Connection, stage_task_id: str
    ) -> ProtectionRecord | None:
        row = connection.execute(
            "SELECT * FROM protection_states WHERE stage_task_id = ?",
            (stage_task_id,),
        ).fetchone()
        if row is None:
            return None
        point = None
        if row["triggered_point_json"] is not None:
            point = self._point_from_dict(
                stage_task_id, _json_value(row["triggered_point_json"])
            )
        if "armed" in row.keys():
            armed = _coerce_bool(row["armed"], "armed")
        else:
            # 旧 schema 无 ``armed`` 列：无法证明“未武装”，对保护适用的主功放一律按
            # 不可确认（armed=True）读取，使安全门/管理层在创建端口、打开尝试之前拒绝；
            # 绝不 ALTER 旧库结构，也不回填。
            armed = True
        return ProtectionRecord(
            stage_task_id=stage_task_id,
            triggered=_coerce_bool(row["triggered"], "triggered"),
            active=_coerce_bool(row["active"], "active"),
            operator_cleared=_coerce_bool(row["operator_cleared"], "operator_cleared"),
            trigger_reason=row["trigger_reason"],
            triggered_round=(
                None if row["triggered_round"] is None else int(row["triggered_round"])
            ),
            triggered_point=point,
            cleared_at=row["cleared_at"],
            armed=armed,
        )

    # ------------------------------------------------------------------
    # 序列化辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _point_to_dict(point: LogicalPointIdentity) -> dict[str, Any]:
        return {
            "stage_task_id": point.stage_task_id,
            "measurement_type": point.measurement_type,
            "scan_round": point.scan_round,
            "frequency_ghz": point.frequency_ghz,
            "path": point.path,
            "target_input_dbm": point.target_input_dbm,
            "power_dbm": point.power_dbm,
            "kind": point.kind,
            "source_power_dbm": point.source_power_dbm,
        }

    @staticmethod
    def _point_from_dict(
        stage_task_id: str, payload: Mapping[str, Any]
    ) -> LogicalPointIdentity:
        if not isinstance(payload, Mapping):
            raise ResumeStoreError(
                "存储的点身份必须是对象", reason_code="point_json_corrupt"
            )
        if payload.get("stage_task_id") != stage_task_id:
            raise ResumeStoreError("存储的点身份属于其它阶段任务")
        return LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type=str(payload["measurement_type"]),
            scan_round=int(payload["scan_round"]),
            frequency_ghz=_coerce_float(payload["frequency_ghz"], "frequency_ghz"),
            path=payload.get("path"),
            target_input_dbm=(
                None
                if payload.get("target_input_dbm") is None
                else _coerce_float(payload["target_input_dbm"], "target_input_dbm")
            ),
            power_dbm=(
                None
                if payload.get("power_dbm") is None
                else _coerce_float(payload["power_dbm"], "power_dbm")
            ),
            kind=payload.get("kind", POINT_KIND_TARGET),
            source_power_dbm=(
                None
                if payload.get("source_power_dbm") is None
                else _coerce_float(payload["source_power_dbm"], "source_power_dbm")
            ),
        )

    @classmethod
    def _position_to_dict(cls, position: RecoveryPosition) -> dict[str, Any]:
        return {
            "stage_task_id": position.stage_task_id,
            "scan_round": position.scan_round,
            "valid_points": position.valid_points,
            "point": (
                None if position.point is None else cls._point_to_dict(position.point)
            ),
        }

    @classmethod
    def _position_from_dict(
        cls, stage_task_id: str, payload: Mapping[str, Any]
    ) -> RecoveryPosition:
        if not isinstance(payload, Mapping):
            raise ResumeStoreError("存储的恢复位置必须是对象")
        if payload.get("stage_task_id") != stage_task_id:
            raise ResumeStoreError("存储的恢复位置属于其它阶段任务")
        point_payload = payload.get("point")
        return RecoveryPosition(
            stage_task_id=stage_task_id,
            scan_round=int(payload["scan_round"]),
            point=(
                None
                if point_payload is None
                else cls._point_from_dict(stage_task_id, point_payload)
            ),
            valid_points=int(payload["valid_points"]),
        )

    @staticmethod
    def _start_position_to_dict(position: ResumeStartPosition) -> dict[str, Any]:
        return {
            "stage_task_id": position.stage_task_id,
            "stage": position.stage,
            "scan_round": position.scan_round,
            "path": position.path,
            "frequency_ghz": position.frequency_ghz,
            "power_dbm": position.power_dbm,
            "target_input_dbm": position.target_input_dbm,
            "reason": position.reason,
        }

    @staticmethod
    def _start_position_from_dict(
        stage_task_id: str, payload: Mapping[str, Any]
    ) -> ResumeStartPosition:
        if not isinstance(payload, Mapping):
            raise ResumeStoreError("存储的恢复起点必须是对象")
        if payload.get("stage_task_id") != stage_task_id:
            raise ResumeStoreError("存储的恢复起点属于其它阶段任务")
        return ResumeStartPosition(
            stage_task_id=stage_task_id,
            stage=str(payload["stage"]),
            scan_round=int(payload["scan_round"]),
            path=payload.get("path"),
            frequency_ghz=_coerce_float(payload["frequency_ghz"], "frequency_ghz"),
            power_dbm=(
                None
                if payload.get("power_dbm") is None
                else _coerce_float(payload["power_dbm"], "power_dbm")
            ),
            target_input_dbm=(
                None
                if payload.get("target_input_dbm") is None
                else _coerce_float(payload["target_input_dbm"], "target_input_dbm")
            ),
            reason=str(payload["reason"]),
        )


__all__ = ["SqliteResumeStore"]
