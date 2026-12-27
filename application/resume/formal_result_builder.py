"""确定性正式结果轮次选择、点摘要与规范正文构建器（S4.1 首次定型并冻结）。

本模块是三类新阶段任务正式结果正文的**唯一构造器**：S4.1 首次发布意图预计算、
R1–R5 恢复重建以及后续 S4.2/S5.1 组合调用都只复用这里的实现，不另写序列化或身份公式。

冻结规则（审查金样见 ``tests/test_resume_formal_result_builder.py``）：

- canonical JSON 字节：``json.dumps(obj, ensure_ascii=False, sort_keys=True,
  separators=(",", ":"), allow_nan=False).encode("utf-8")``（UTF-8 无 BOM、键按
  Unicode 码点排序、紧凑分隔符、有限数值禁止 NaN/Infinity）。
- 数值规范化：``int``（非 ``bool``）保持整数；``float`` 必须为有限值，``-0.0``/``0.0``
  归一为整数 ``0``，其余保持 Python 最短 round-trip 浮点序列化；拒绝 ``bool``/非有限
  数值出现在 ``raw_measurement_values`` 中。
- ``source_rounds``：线损 ``{"path1": {频率键: round_id}, "path2": {...}}``（路径仅
  ``path1``/``path2``，顺序 ``path1``→``path2``）；驱放/主功放 ``{频率键: round_id}``。
  频率键为规范 GHz 十进制字符串（``str(float(f))``），``round_id`` 为正整数。
- ``points_digest`` 输入固定四键：``stage_task_id/measurement_type/stage/entries``。
  每个 entry 固定七键：``logical_kind/path/frequency_key/round_id/logical_coordinates/
  raw_measurement_values/valid``，仅 ``valid is True`` 的有效点进入。排序键为
  ``(logical_kind 声明序, path, 冻结频率计划序号, round_id, logical_coordinates 规范 JSON)``。
  明确不含 ``measurement_id``、``created_at``、绝对路径或随机值。
- ``measurement_id = f"{stage}_{SHA256(f'{stage_task_id}|{stage}|{source_rounds_digest}|{points_digest}')[:32]}"``。
- 正文仅含 ``measurement_result_from_document`` 允许的公共六字段
  ``measurement_type/status/run_id/measurement_id/created_at/schema_version`` 与类型数据字段
  （线损 ``cable_losses``、驱放 ``raw_points``+``target_mapping``、主功放 ``results``），
  固定元数据取自目标阶段任务行，不写入动态构建时间、随机值或绝对路径。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
from typing import Any

from application.dto.measurement_results import (
    AmplifierMeasurementResult,
    CableLossMeasurementResult,
    DriverPowerMappingMeasurementResult,
    measurement_result_from_document,
    require_measurement_identity,
    validate_measurement_id,
)
from domain.measurement.calculations import (
    calculate_cable_losses,
    calculate_compression_result,
)
from domain.measurement.values import (
    CableLossTable,
    Decibels,
    Frequency,
    Percent,
    PowerDbm,
)
from domain.resume.models import (
    FORMAL_RESULT_STATUS_COMPLETED,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    STAGE_SPECS,
    CompletionMarkers,
    CommittedPoint,
    PlannedMeasurementGrid,
    ProtectionRecord,
    ResumeContractError,
    ScanRound,
    ScanRoundStatus,
    formal_result_schema_for_stage,
    measurement_type_for_stage,
    parse_stage_task_id,
    select_amplifier_formal_rounds,
    select_driver_mapping_formal_rounds,
    select_formal_result_round,
    validate_run_id_for_resume,
)


LOGICAL_KINDS: tuple[str, ...] = (
    "cable_loss_path",
    "driver_raw_point",
    "driver_target_point",
    "amplifier_power_point",
)
_LOGICAL_KIND_ORDER = {name: index for index, name in enumerate(LOGICAL_KINDS)}
_PATH_ORDER = {None: 0, "path1": 1, "path2": 2}

ENTRY_FIELDS = frozenset(
    {
        "logical_kind",
        "path",
        "frequency_key",
        "round_id",
        "logical_coordinates",
        "raw_measurement_values",
        "valid",
    }
)
POINTS_DIGEST_FIELDS = frozenset(
    {"stage_task_id", "measurement_type", "stage", "entries"}
)

_SOURCE_ROUND_FIELDS = (
    "source_rounds",
    "source_rounds_digest",
)
INTENT_PRECOMPUTED_FIELDS: tuple[str, ...] = (
    "measurement_id",
    "result_path",
    "staging_path",
    "planned_sha256",
    "size_bytes",
    "source_rounds",
    "source_rounds_digest",
    "points_digest",
)
INTENT_FIXED_METADATA_FIELDS: tuple[str, ...] = (
    "stage_task_id",
    "run_id",
    "measurement_type",
    "stage",
    "created_at",
    "schema_version",
    "formal_status",
)

_FREQUENCY_EPSILON = 1e-9

# 各逻辑点种类固定抽取的标量测量字段（均必须来自持久化点正文且为有限数值）；
# 排除路径/路径完成位等提交顺序簿记字段，使非顺序提交路径顺序不改变 points_digest。
_CABLE_NUMERIC_VALUE_FIELDS = ("loss_db", "raw_dbm")
_DRIVER_RAW_VALUE_FIELDS = (
    "source_power_dbm",
    "driver_output_power_dbm",
    "gain_db",
    "analyzer_raw_dbm",
)
_DRIVER_TARGET_VALUE_FIELDS = (
    "target_input_power_dbm",
    "source_power_dbm",
    "driver_output_power_dbm",
    "gain_db",
)
_AMPLIFIER_NUMERIC_VALUE_FIELDS = (
    "target_input_power_dbm",
    "input_power_dut_dbm",
    "sg_power_dbm",
    "output_power_dut_dbm",
    "gain_db",
    "dc_power_w",
    "efficiency_percent",
    "compression_db",
)

_FORMAL_DATA_FIELDS: Mapping[str, tuple[str, ...]] = {
    STAGE_CABLE_LOSS: ("cable_losses",),
    STAGE_DRIVER_MAPPING: ("raw_points", "target_mapping"),
    STAGE_AMPLIFIER: ("results",),
}


class SourceRoundSelectionError(ValueError):
    """正式源轮次选择失败；``reason_code`` 为持久化 intent 的稳定原因码。"""

    def __init__(self, reason_code: str, message: str = "") -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"source round selection failed: {self.reason_code}")


class FormalResultBuildError(ValueError):
    """正式结果预计算/正文构建失败；``reason_code`` 为稳定机器可读原因码。"""

    def __init__(self, reason_code: str, message: str = "") -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"formal result build failed: {self.reason_code}")


@dataclass(frozen=True)
class FormalResultPlan:
    """一次确定性正式结果预计算的全部不可变输出。"""

    document: Mapping[str, Any]
    body: bytes
    measurement_id: str
    source_rounds: Mapping[str, Any]
    source_rounds_digest: str
    points_digest: str
    planned_sha256: str
    size_bytes: int


def canonical_json_bytes(value: Any) -> bytes:
    """共享 canonical JSON 字节（UTF-8 无 BOM、键排序、紧凑分隔符、禁 NaN/Infinity）。"""
    return json.dumps(
        normalize_canonical_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FormalResultBuildError("non_finite_number", f"{label} 必须是有限数值")
    number = float(value)
    if not math.isfinite(number):
        raise FormalResultBuildError("non_finite_number", f"{label} 禁止 NaN/Infinity")
    return number


def normalize_canonical_value(value: Any) -> Any:
    """规范化值：整数保持整数、浮点 ``-0.0``→``0`` 且禁止非有限值，映射键转为字符串。"""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise FormalResultBuildError(
                "non_finite_number", "规范 JSON 禁止 NaN 或 Infinity"
            )
        return 0 if value == 0.0 else float(value)
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            text = str(key)
            if text in normalized:
                raise FormalResultBuildError(
                    "duplicate_coordinate_key", f"规范化后重复键: {text!r}"
                )
            normalized[text] = normalize_canonical_value(item)
        return normalized
    if isinstance(value, (list, tuple)):
        return [normalize_canonical_value(item) for item in value]
    raise FormalResultBuildError(
        "unsupported_value_type", f"不支持的规范 JSON 值类型: {type(value).__name__}"
    )


def canonical_frequency_key(value: Any) -> str:
    """规范 GHz 十进制字符串（与正式结果文档 ``Frequency.key`` 一致）。"""
    number = _finite_number(value, "frequency_ghz")
    if number <= 0:
        raise FormalResultBuildError("invalid_frequency", "频率必须大于 0")
    text = str(float(number))
    return "0.0" if text == "-0.0" else text


def _require_positive_round_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise FormalResultBuildError(
            "invalid_round_id", f"round_id 必须是正整数，收到 {value!r}"
        )
    return int(value)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def result_path_for(stage: str, measurement_id: str) -> str:
    return f"test_results/{stage}/{measurement_id}.json"


def staging_path_for(stage: str, measurement_id: str, operation_id: str) -> str:
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise FormalResultBuildError("invalid_operation_id", "operation_id 必须非空")
    if "/" in operation_id or "\\" in operation_id or ".." in operation_id:
        raise FormalResultBuildError(
            "invalid_operation_id", f"operation_id 不得包含路径分隔符: {operation_id!r}"
        )
    return (
        f"test_results/{stage}/.resume_staging/"
        f"{measurement_id}.{operation_id}.tmp.json"
    )


def compute_measurement_id(
    stage_task_id: str,
    stage: str,
    source_rounds_digest: str,
    points_digest: str,
) -> str:
    """按唯一冻结公式生成 ``measurement_id`` 并过 DTO 身份校验。"""
    identity_text = f"{stage_task_id}|{stage}|{source_rounds_digest}|{points_digest}"
    measurement_id = f"{stage}_{sha256_hex(identity_text.encode('utf-8'))[:32]}"
    return validate_measurement_id(measurement_id)


def validate_source_rounds(
    stage: str,
    source_rounds: Any,
    *,
    grid: PlannedMeasurementGrid | None = None,
) -> dict[str, Any]:
    """校验 ``source_rounds`` 固定结构/键/正整数 round_id，返回规范插入序映射。"""
    if stage not in STAGE_SPECS or not isinstance(source_rounds, Mapping) or not source_rounds:
        raise FormalResultBuildError(
            "invalid_source_rounds", "source_rounds 必须是非空映射且阶段合法"
        )
    if stage == STAGE_CABLE_LOSS:
        if set(source_rounds) != {"path1", "path2"}:
            raise FormalResultBuildError(
                "invalid_source_rounds", "线损 source_rounds 路径键仅允许 path1/path2"
            )
        normalized: dict[str, Any] = {}
        for path in ("path1", "path2"):
            bucket = source_rounds[path]
            if not isinstance(bucket, Mapping) or not bucket:
                raise FormalResultBuildError(
                    "missing_source_round", f"{path} 源轮次映射为空"
                )
            normalized_bucket: dict[str, int] = {}
            for frequency_key in _sorted_frequency_keys(bucket):
                normalized_bucket[frequency_key] = _require_positive_round_id(
                    bucket[frequency_key]
                )
            if grid is not None and grid.frequencies:
                expected_keys = {canonical_frequency_key(f) for f in grid.frequencies}
                if set(normalized_bucket) != expected_keys:
                    raise FormalResultBuildError(
                        "missing_source_round", f"{path} 未覆盖全部冻结频点"
                    )
            normalized[path] = normalized_bucket
        return normalized

    normalized_freq: dict[str, int] = {}
    for frequency_key in _sorted_frequency_keys(source_rounds):
        normalized_freq[frequency_key] = _require_positive_round_id(
            source_rounds[frequency_key]
        )
    if grid is not None and grid.frequencies:
        expected_keys = {canonical_frequency_key(f) for f in grid.frequencies}
        if set(normalized_freq) != expected_keys:
            raise FormalResultBuildError(
                "missing_source_round", "source_rounds 未覆盖全部冻结频点"
            )
    return normalized_freq


def _sorted_frequency_keys(mapping: Mapping[Any, Any]) -> list[str]:
    """验证键为规范 GHz 十进制字符串并按数值升序返回。"""
    keys = list(mapping.keys())
    parsed: list[tuple[float, str]] = []
    for key in keys:
        if not isinstance(key, str) or not key.strip():
            raise FormalResultBuildError(
                "non_canonical_frequency_key", f"频率键必须是非空字符串: {key!r}"
            )
        try:
            number = float(key)
        except ValueError as error:
            raise FormalResultBuildError(
                "non_canonical_frequency_key", f"频率键不是十进制数字: {key!r}"
            ) from error
        if not math.isfinite(number) or number <= 0:
            raise FormalResultBuildError(
                "non_canonical_frequency_key", f"频率键必须为有限正数: {key!r}"
            )
        if canonical_frequency_key(number) != key:
            raise FormalResultBuildError(
                "non_canonical_frequency_key",
                f"频率键必须是规范 GHz 十进制字符串: {key!r}",
            )
        parsed.append((number, key))
    return [key for _number, key in sorted(parsed, key=lambda item: item[0])]


# ---------------------------------------------------------------------------
# 持久事实 → 源轮次选择 / 有效点投影
# ---------------------------------------------------------------------------


def _same_number(left: Any, right: Any) -> bool:
    try:
        return abs(float(left) - float(right)) <= _FREQUENCY_EPSILON
    except (TypeError, ValueError):
        return False


def _rounds_by_id(rounds: Sequence[ScanRound]) -> dict[int, ScanRound]:
    by_id: dict[int, ScanRound] = {}
    for item in rounds:
        if not isinstance(item, ScanRound):
            raise SourceRoundSelectionError(
                "source_round_conflict", "轮次记录必须是 ScanRound"
            )
        if item.scan_round in by_id:
            raise SourceRoundSelectionError(
                "duplicate_source_round", f"轮次号重复: {item.scan_round}"
            )
        by_id[item.scan_round] = item
    return by_id


def _protection_blocks(protection: ProtectionRecord | Mapping[str, Any] | None) -> bool:
    if protection is None:
        return False
    if isinstance(protection, ProtectionRecord):
        return protection.blocks_resume
    if isinstance(protection, Mapping):
        active = bool(protection.get("active", False))
        cleared = bool(protection.get("operator_cleared", False))
        return active and not cleared
    return False


def select_formal_source_rounds(
    stage: str,
    grid: PlannedMeasurementGrid,
    rounds: Iterable[ScanRound],
    points: Iterable[CommittedPoint],
    *,
    markers_by_round: Mapping[int, CompletionMarkers] | None = None,
    protection: ProtectionRecord | Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[CommittedPoint, ...]]:
    """按阶段类型与冻结计划顺序选择唯一有效源轮次，并返回被选有效点元组。

    失败抛 ``SourceRoundSelectionError``（``reason_code`` 取自
    ``missing_source_round``/``duplicate_source_round``/``protected_round``/
    ``source_round_conflict``），绝不从多候选中任取其一。
    """
    if not isinstance(grid, PlannedMeasurementGrid) or grid.stage != stage:
        raise SourceRoundSelectionError("missing_source_round", "冻结网格与阶段不符")
    if _protection_blocks(protection):
        raise SourceRoundSelectionError(
            "protected_round", "存在未清除的保护状态，拒绝选择正式源轮次"
        )
    round_list = tuple(rounds)
    point_list = tuple(points)
    round_map = _rounds_by_id(round_list)

    for item in point_list:
        if not isinstance(item, CommittedPoint):
            raise SourceRoundSelectionError("source_round_conflict", "点记录类型非法")
        if item.point.stage_task_id != grid.stage_task_id:
            raise SourceRoundSelectionError(
                "source_round_conflict", "点记录不属于目标阶段任务"
            )

    if stage == STAGE_CABLE_LOSS:
        return _select_cable_loss_source_rounds(grid, round_list, point_list, round_map)
    if stage == STAGE_DRIVER_MAPPING:
        return _select_driver_source_rounds(grid, round_list, point_list)
    if stage == STAGE_AMPLIFIER:
        return _select_amplifier_source_rounds(
            grid, round_list, point_list, markers_by_round, protection
        )
    raise SourceRoundSelectionError("source_round_conflict", f"未知阶段: {stage!r}")


def _select_cable_loss_source_rounds(
    grid: PlannedMeasurementGrid,
    round_list: tuple[ScanRound, ...],
    point_list: tuple[CommittedPoint, ...],
    round_map: dict[int, ScanRound],
) -> tuple[dict[str, Any], tuple[CommittedPoint, ...]]:
    planned_paths = tuple(p for p in ("path1", "path2") if p in grid.paths)
    if not planned_paths:
        raise SourceRoundSelectionError("missing_source_round", "线损计划没有路径")

    # S1.1 冻结规则：线损全阶段只允许唯一一个完成非保护有效轮次进入正式结果。
    valid_completed = [r for r in round_list if r.is_valid_completed]
    if len(valid_completed) > 1:
        raise SourceRoundSelectionError(
            "source_round_conflict",
            "线损存在多个完成非保护有效轮次，违反唯一正式轮次约束",
        )
    if not valid_completed:
        if any(
            item.protection_triggered or item.status is ScanRoundStatus.PROTECTION_ABORTED
            for item in round_list
        ):
            raise SourceRoundSelectionError(
                "protected_round", "线损仅有保护中止扫描轮次"
            )
        raise SourceRoundSelectionError(
            "missing_source_round", "线损没有完成且非保护的有效扫描轮次"
        )
    try:
        chosen_round = select_formal_result_round(
            round_list, stage_task_id=grid.stage_task_id
        )
    except ResumeContractError as error:
        raise SourceRoundSelectionError("source_round_conflict", str(error)) from error
    chosen_round_id = chosen_round.scan_round

    source_rounds: dict[str, dict[str, int]] = {}
    selected_points: list[CommittedPoint] = []
    problems: list[tuple[str, str]] = []
    for path in planned_paths:
        bucket: dict[str, int] = {}
        for frequency in sorted(grid.frequencies):
            in_round = [
                item
                for item in point_list
                if item.point.scan_round == chosen_round_id
                and item.point.path == path
                and _same_number(item.point.frequency_ghz, frequency)
            ]
            valid_in_round = [item for item in in_round if item.is_valid_measured_point]
            if len(valid_in_round) > 1:
                problems.append(
                    (
                        "duplicate_source_round",
                        f"{path}@{frequency:g} 在唯一有效轮内存在多个逻辑点",
                    )
                )
                continue
            if len(valid_in_round) == 1:
                bucket[canonical_frequency_key(frequency)] = chosen_round_id
                selected_points.append(valid_in_round[0])
                continue
            other_valid = [
                item
                for item in point_list
                if item.point.scan_round != chosen_round_id
                and item.point.path == path
                and _same_number(item.point.frequency_ghz, frequency)
                and item.is_valid_measured_point
                and item.point.scan_round in round_map
                and round_map[item.point.scan_round].is_valid_completed
            ]
            if other_valid:
                problems.append(
                    ("source_round_conflict", f"{path}@{frequency:g} 多候选完成轮次")
                )
            elif in_round:
                problems.append(
                    ("missing_source_round", f"{path}@{frequency:g} 点未完整或无效")
                )
            else:
                problems.append(
                    ("missing_source_round", f"{path}@{frequency:g} 缺少有效点")
                )
        source_rounds[path] = bucket

    if problems:
        priority = {
            "protected_round": 0,
            "source_round_conflict": 1,
            "duplicate_source_round": 2,
            "missing_source_round": 3,
        }
        code = min((item[0] for item in problems), key=lambda c: priority[c])
        raise SourceRoundSelectionError(code, "; ".join(text for _c, text in problems))

    return source_rounds, tuple(selected_points)


def _select_driver_source_rounds(
    grid: PlannedMeasurementGrid,
    round_list: tuple[ScanRound, ...],
    point_list: tuple[CommittedPoint, ...],
) -> tuple[dict[str, Any], tuple[CommittedPoint, ...]]:
    round_map = {item.scan_round: item for item in round_list}
    try:
        selected = select_driver_mapping_formal_rounds(
            round_list, point_list, grid, require_all_frequencies=False
        )
    except ResumeContractError as error:
        raise SourceRoundSelectionError("source_round_conflict", str(error)) from error
    problems: list[tuple[str, str]] = []
    for frequency in grid.frequencies:
        if frequency in selected:
            continue
        related_round_ids = {
            item.point.scan_round
            for item in point_list
            if _same_number(item.point.frequency_ghz, frequency)
            and item.point.kind in (POINT_KIND_TARGET, POINT_KIND_DRIVER_RAW)
        }
        related_rounds = [
            round_map[rid] for rid in sorted(related_round_ids) if rid in round_map
        ]
        if not related_rounds:
            problems.append(("missing_source_round", f"{frequency:g} GHz 无相关轮次"))
            continue
        latest = max(related_rounds, key=lambda r: r.scan_round)
        if latest.protection_triggered or latest.status is ScanRoundStatus.PROTECTION_ABORTED:
            problems.append(("protected_round", f"{frequency:g} GHz 最新轮受保护中止"))
        else:
            problems.append(("missing_source_round", f"{frequency:g} GHz 完整目标网格轮次缺失"))

    if problems:
        priority = {"protected_round": 0, "missing_source_round": 1}
        code = min((item[0] for item in problems), key=lambda c: priority[c])
        raise SourceRoundSelectionError(code, "; ".join(text for _c, text in problems))

    source_rounds: dict[str, int] = {}
    selected_points: list[CommittedPoint] = []
    for frequency in sorted(grid.frequencies):
        chosen = selected.get(frequency)
        if chosen is None:
            raise SourceRoundSelectionError(
                "missing_source_round", f"{frequency:g} GHz 缺少正式源轮次"
            )
        source_rounds[canonical_frequency_key(frequency)] = chosen.scan_round
        for item in point_list:
            if (
                item.point.scan_round != chosen.scan_round
                or not _same_number(item.point.frequency_ghz, frequency)
                or not item.is_valid_measured_point
            ):
                continue
            if item.point.kind == POINT_KIND_DRIVER_RAW:
                selected_points.append(item)
            elif (
                item.point.kind == POINT_KIND_TARGET
                and item.point.target_input_dbm is not None
                and any(
                    _same_number(item.point.target_input_dbm, target)
                    for target in grid.target_inputs_dbm
                )
            ):
                selected_points.append(item)
    _validate_unique_logical_entries(stage=STAGE_DRIVER_MAPPING, selected_points=selected_points)
    return source_rounds, tuple(selected_points)


def _select_amplifier_source_rounds(
    grid: PlannedMeasurementGrid,
    round_list: tuple[ScanRound, ...],
    point_list: tuple[CommittedPoint, ...],
    markers_by_round: Mapping[int, CompletionMarkers] | None,
    protection: ProtectionRecord | Mapping[str, Any] | None,
) -> tuple[dict[str, Any], tuple[CommittedPoint, ...]]:
    protection_record = protection if isinstance(protection, ProtectionRecord) else None
    try:
        selected = select_amplifier_formal_rounds(
            round_list,
            point_list,
            grid,
            markers_by_round=markers_by_round,
            require_all_frequencies=False,
            require_markers=True,
            protection=protection_record,
        )
    except ResumeContractError as error:
        raise SourceRoundSelectionError("source_round_conflict", str(error)) from error
    round_map = {item.scan_round: item for item in round_list}
    problems: list[tuple[str, str]] = []
    for frequency in grid.frequencies:
        if frequency in selected:
            continue
        related_round_ids = {
            item.point.scan_round
            for item in point_list
            if _same_number(item.point.frequency_ghz, frequency)
        }
        related_rounds = [
            round_map[rid] for rid in sorted(related_round_ids) if rid in round_map
        ]
        latest = (
            max(related_rounds, key=lambda r: r.scan_round) if related_rounds else None
        )
        if latest is not None and (
            latest.protection_triggered
            or latest.status is ScanRoundStatus.PROTECTION_ABORTED
        ):
            problems.append(("protected_round", f"{frequency:g} GHz 最新轮受保护中止"))
        else:
            problems.append(("missing_source_round", f"{frequency:g} GHz 有效闭合轮缺失"))

    if problems:
        priority = {"protected_round": 0, "missing_source_round": 1}
        code = min((item[0] for item in problems), key=lambda c: priority[c])
        raise SourceRoundSelectionError(code, "; ".join(text for _c, text in problems))

    source_rounds: dict[str, int] = {}
    selected_points: list[CommittedPoint] = []
    for frequency in sorted(grid.frequencies):
        chosen = selected.get(frequency)
        if chosen is None:
            raise SourceRoundSelectionError(
                "missing_source_round", f"{frequency:g} GHz 缺少正式源轮次"
            )
        source_rounds[canonical_frequency_key(frequency)] = chosen.scan_round
        for item in point_list:
            if (
                item.point.scan_round != chosen.scan_round
                or not _same_number(item.point.frequency_ghz, frequency)
                or not item.is_counted_valid_point
            ):
                continue
            if item.point.power_dbm is None or not any(
                _same_number(item.point.power_dbm, power)
                for power in grid.power_points_dbm
            ):
                continue
            selected_points.append(item)
    _validate_unique_logical_entries(stage=STAGE_AMPLIFIER, selected_points=selected_points)
    return source_rounds, tuple(selected_points)


def _validate_unique_logical_entries(
    *, stage: str, selected_points: Sequence[CommittedPoint]
) -> None:
    seen: set[tuple[Any, ...]] = set()
    for item in selected_points:
        point = item.point
        key = (
            point.frequency_ghz,
            point.path,
            round(float(point.power_dbm), 6) if point.power_dbm is not None else None,
            round(float(point.target_input_dbm), 6)
            if point.target_input_dbm is not None
            else None,
            point.kind,
            round(float(point.source_power_dbm), 6)
            if point.source_power_dbm is not None
            else None,
        )
        if key in seen:
            raise SourceRoundSelectionError(
                "duplicate_source_round", f"同轮同一逻辑点重复: {key!r}"
            )
        seen.add(key)


# ---------------------------------------------------------------------------
# point_entries 投影与摘要
# ---------------------------------------------------------------------------


def project_point_entries(
    stage: str,
    grid: PlannedMeasurementGrid,
    selected_points: Iterable[CommittedPoint],
    source_rounds: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    """把已选轮次中的有效点投影为冻结七字段 ``point_entries``（仅 ``valid=True``）。"""
    validated_rounds = validate_source_rounds(stage, source_rounds, grid=grid)
    grid_frequencies = tuple(float(f) for f in grid.frequencies)
    entries: list[dict[str, Any]] = []

    for item in selected_points:
        if not isinstance(item, CommittedPoint) or not item.is_valid_measured_point:
            continue
        point = item.point
        frequency = next(
            (f for f in grid_frequencies if _same_number(point.frequency_ghz, f)), None
        )
        if frequency is None:
            continue
        frequency_key = canonical_frequency_key(frequency)
        if stage == STAGE_CABLE_LOSS:
            path = point.path
            if path not in ("path1", "path2"):
                continue
            if validated_rounds[path].get(frequency_key) != point.scan_round:
                continue
            logical_kind = "cable_loss_path"
            logical_coordinates = {"path": path, "frequency": float(frequency)}
            raw_values = _extract_fixed_numeric_values(
                item.values,
                _CABLE_NUMERIC_VALUE_FIELDS,
                optional_defaults={"raw_dbm": lambda e, v: -e["loss_db"]},
            )
        elif stage == STAGE_DRIVER_MAPPING:
            path = None
            if validated_rounds.get(frequency_key) != point.scan_round:
                continue
            if point.kind == POINT_KIND_DRIVER_RAW:
                logical_kind = "driver_raw_point"
                source_power = _first_finite(
                    item.values, "source_power_dbm", point.source_power_dbm
                )
                logical_coordinates = {
                    "frequency": float(frequency),
                    "round": int(point.scan_round),
                    "source_power_dbm": source_power,
                    "target_power_dbm": None,
                }
                raw_values = _extract_fixed_numeric_values(
                    item.values,
                    _DRIVER_RAW_VALUE_FIELDS,
                    optional_defaults={
                        "analyzer_raw_dbm": lambda e, v: e["driver_output_power_dbm"]
                    },
                )
            elif point.kind == POINT_KIND_TARGET:
                target_value = next(
                    (
                        target
                        for target in grid.target_inputs_dbm
                        if point.target_input_dbm is not None
                        and _same_number(point.target_input_dbm, target)
                    ),
                    None,
                )
                if target_value is None:
                    continue
                logical_kind = "driver_target_point"
                source_power = _first_finite(
                    item.values, "source_power_dbm", point.source_power_dbm
                )
                logical_coordinates = {
                    "frequency": float(frequency),
                    "round": int(point.scan_round),
                    "source_power_dbm": source_power,
                    "target_power_dbm": float(target_value),
                }
                raw_values = _extract_fixed_numeric_values(
                    item.values, _DRIVER_TARGET_VALUE_FIELDS
                )
            else:
                continue
        elif stage == STAGE_AMPLIFIER:
            path = None
            if validated_rounds.get(frequency_key) != point.scan_round:
                continue
            planned_power = next(
                (
                    power
                    for power in grid.power_points_dbm
                    if point.power_dbm is not None
                    and _same_number(point.power_dbm, power)
                ),
                None,
            )
            if planned_power is None:
                continue
            logical_kind = "amplifier_power_point"
            logical_coordinates = {
                "frequency": float(frequency),
                "round": int(point.scan_round),
                "planned_power_point": float(planned_power),
            }
            raw_values = _extract_fixed_numeric_values(
                item.values,
                _AMPLIFIER_NUMERIC_VALUE_FIELDS,
                optional_defaults={
                    "input_power_dut_dbm": lambda e, v: e["target_input_power_dbm"],
                    "sg_power_dbm": lambda e, v: e["target_input_power_dbm"],
                    "dc_power_w": 0.0,
                    "efficiency_percent": 0.0,
                    "compression_db": 0.0,
                },
            )
        else:
            raise FormalResultBuildError("invalid_stage", f"未知阶段: {stage!r}")

        entries.append(
            {
                "logical_kind": logical_kind,
                "path": path,
                "frequency_key": frequency_key,
                "round_id": int(point.scan_round),
                "logical_coordinates": logical_coordinates,
                "raw_measurement_values": raw_values,
                "valid": True,
            }
        )

    return tuple(_canonicalize_point_entries(entries, grid))


def _first_finite(values: Mapping[str, Any], key: str, fallback: Any) -> float:
    value = values.get(key) if isinstance(values, Mapping) else None
    candidate = value if value is not None else fallback
    return _finite_number(candidate, key)


def _extract_fixed_numeric_values(
    values: Mapping[str, Any],
    preferred_keys: Sequence[str],
    *,
    optional_defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按固定字段清单提取有限标量测量数值。

    字段名集合固定为 ``preferred_keys``（另加扁平供电通道键）；可选附带字段缺省/为
    ``None`` 时沿用正式正文重建的确定性回退值（不伪造随机量），一旦出现非 ``None``
    的非数值/布尔/NaN/Inf 值则抛 ``non_finite_number``；核心必需字段缺失抛
    ``incomplete_point_values``（builder 预计算未完成）。
    """
    if not isinstance(values, Mapping):
        raise FormalResultBuildError(
            "incomplete_point_values", "持久点正文不是映射"
        )
    optional = dict(optional_defaults or {})
    extracted: dict[str, Any] = {}
    for key in preferred_keys:
        if key in values and values[key] is not None:
            value = values[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise FormalResultBuildError(
                    "non_finite_number", f"raw_measurement_values.{key} 必须是有限数值"
                )
            extracted[key] = _finite_number(value, f"raw_measurement_values.{key}")
        elif key in optional:
            fallback = optional[key]
            resolved = fallback(extracted, values) if callable(fallback) else fallback
            extracted[key] = _finite_number(resolved, f"raw_measurement_values.{key}")
        else:
            raise FormalResultBuildError(
                "incomplete_point_values", f"持久点正文缺少测量字段 {key}"
            )
    # 主功放等供电通道电压/电流字典按固定 ``voltage.<ch>``/``current.<ch>`` 扁平键纳入摘要，
    # 确保正文 sweep_data 中使用的所有供电读数同样受 points_digest 覆盖。
    for field_name in ("voltages", "currents"):
        field_value = values.get(field_name)
        if isinstance(field_value, Mapping):
            prefix = "voltage" if field_name == "voltages" else "current"
            for channel, channel_value in sorted(
                field_value.items(), key=lambda pair: str(pair[0])
            ):
                if channel_value is None:
                    continue
                key = f"{prefix}.{channel}"
                extracted[key] = _finite_number(channel_value, key)
    return extracted


def _canonicalize_point_entries(
    entries: Iterable[Mapping[str, Any]],
    grid: PlannedMeasurementGrid | Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    frequencies = _grid_frequencies(grid)
    frequency_rank = {
        canonical_frequency_key(value): index for index, value in enumerate(frequencies)
    }
    normalized_entries: list[dict[str, Any]] = []

    for raw_entry in entries:
        if not isinstance(raw_entry, Mapping):
            raise FormalResultBuildError("invalid_point_entry", "point entry 必须是映射")
        unknown = set(raw_entry) - ENTRY_FIELDS
        if unknown:
            raise FormalResultBuildError(
                "invalid_point_entry",
                "point entry 含非冻结字段: " + ", ".join(sorted(unknown)),
            )
        valid = raw_entry.get("valid")
        if not isinstance(valid, bool):
            raise FormalResultBuildError("invalid_point_entry", "entry.valid 必须是 bool")
        if valid is not True:
            continue
        logical_kind = raw_entry.get("logical_kind")
        if logical_kind not in _LOGICAL_KIND_ORDER:
            raise FormalResultBuildError(
                "invalid_point_entry", f"未知 logical_kind: {logical_kind!r}"
            )
        path = raw_entry.get("path")
        if path not in (None, "path1", "path2"):
            raise FormalResultBuildError("invalid_point_entry", f"path 非法: {path!r}")
        frequency_key = raw_entry.get("frequency_key")
        if not isinstance(frequency_key, str) or not frequency_key.strip():
            raise FormalResultBuildError(
                "invalid_point_entry", f"frequency_key 必须是字符串: {frequency_key!r}"
            )
        try:
            freq_number = float(frequency_key)
        except ValueError as error:
            raise FormalResultBuildError(
                "invalid_point_entry", f"frequency_key 不是十进制数字: {frequency_key!r}"
            ) from error
        if not math.isfinite(freq_number) or canonical_frequency_key(freq_number) != frequency_key:
            raise FormalResultBuildError(
                "invalid_point_entry", f"frequency_key 非规范 GHz 字符串: {frequency_key!r}"
            )
        round_id = _require_positive_round_id(raw_entry.get("round_id"))
        coordinates = raw_entry.get("logical_coordinates")
        if not isinstance(coordinates, Mapping):
            raise FormalResultBuildError(
                "invalid_point_entry", "logical_coordinates 必须是对象"
            )
        raw_values = raw_entry.get("raw_measurement_values")
        if not isinstance(raw_values, Mapping):
            raise FormalResultBuildError(
                "invalid_point_entry", "raw_measurement_values 必须是对象"
            )
        normalized_raw_values: dict[str, Any] = {}
        for key, value in raw_values.items():
            if not isinstance(key, str) or not key:
                raise FormalResultBuildError(
                    "invalid_point_entry", "raw_measurement_values 键必须是非空字符串"
                )
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise FormalResultBuildError(
                    "invalid_point_entry",
                    f"raw_measurement_values.{key} 必须是有限数值",
                )
            normalized_raw_values[key] = _finite_number(
                value, f"raw_measurement_values.{key}"
            )

        normalized_entries.append(
            {
                "logical_kind": logical_kind,
                "path": path,
                "frequency_key": frequency_key,
                "round_id": round_id,
                "logical_coordinates": normalize_canonical_value(coordinates),
                "raw_measurement_values": normalize_canonical_value(
                    normalized_raw_values
                ),
                "valid": True,
            }
        )

    fallback_rank = len(frequency_rank)
    normalized_entries.sort(
        key=lambda item: (
            _LOGICAL_KIND_ORDER[item["logical_kind"]],
            _PATH_ORDER[item["path"]],
            frequency_rank.get(item["frequency_key"], fallback_rank),
            item["round_id"],
            canonical_json_bytes(item["logical_coordinates"]),
        )
    )
    return normalized_entries


def _grid_frequencies(
    grid: PlannedMeasurementGrid | Mapping[str, Any] | None,
) -> tuple[Any, ...]:
    if grid is None:
        return ()
    if isinstance(grid, PlannedMeasurementGrid):
        return tuple(grid.frequencies)
    if isinstance(grid, Mapping):
        value = grid.get("frequencies", ())
        return tuple(value) if isinstance(value, (list, tuple)) else ()
    return tuple(getattr(grid, "frequencies", ()) or ())


# ---------------------------------------------------------------------------
# 类型数据字段投影（供 document=None 时从持久点重建）
# ---------------------------------------------------------------------------


def _frozen_driver_enabled(config: Mapping[str, Any] | None) -> bool:
    if not isinstance(config, Mapping):
        return True
    candidates: list[Any] = []
    test_plan = config.get("test_plan")
    if isinstance(test_plan, Mapping):
        candidates.append(test_plan.get("driver_enabled"))
        mode = test_plan.get("driver_mode")
        if isinstance(mode, Mapping):
            candidates.append(mode.get("enabled"))
    candidates.append(config.get("driver_enabled"))
    mode = config.get("driver_mode")
    if isinstance(mode, Mapping):
        candidates.append(mode.get("enabled"))
    for value in candidates:
        if isinstance(value, bool):
            return value
    return True


def _frozen_compression_target_db(config: Mapping[str, Any] | None) -> float:
    candidates: list[Any] = []
    if isinstance(config, Mapping):
        candidates.extend(
            [
                config.get("compression_target_db"),
                config.get("compression_target"),
                config.get("compression_db"),
            ]
        )
        test_plan = config.get("test_plan")
        if isinstance(test_plan, Mapping):
            compression = test_plan.get("compression_point")
            if isinstance(compression, Mapping):
                candidates.append(compression.get("type"))
            candidates.append(test_plan.get("compression_point"))
    for value in candidates:
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            number = _finite_number(value, "compression_target_db")
            if number > 0:
                return number
        elif isinstance(value, str) and value.strip():
            try:
                parsed_db = Decibels.parse(value.strip()).db
            except (ValueError, TypeError, ArithmeticError):
                continue
            if math.isfinite(parsed_db) and parsed_db > 0:
                return parsed_db
    return 1.0


def _point_number(values: Mapping[str, Any], *keys: str, default: float | None = None) -> float:
    for key in keys:
        if key in values and values[key] is not None:
            return _finite_number(values[key], key)
    if default is not None:
        return default
    raise FormalResultBuildError(
        "incomplete_point_values", f"点正文缺少数值字段 {keys[0]}"
    )


def project_formal_data(
    stage: str,
    grid: PlannedMeasurementGrid,
    source_rounds: Mapping[str, Any],
    selected_points: Sequence[CommittedPoint],
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """从目标阶段任务选中有效轮次的持久点重建正式结果类型数据字段（无路径/随机量）。"""
    validated_rounds = validate_source_rounds(stage, source_rounds, grid=grid)
    points = tuple(selected_points)

    if stage == STAGE_CABLE_LOSS:
        driver_enabled = _frozen_driver_enabled(config)
        losses: dict[str, Any] = {}
        for frequency in sorted(grid.frequencies):
            frequency_key = canonical_frequency_key(frequency)
            by_path: dict[str, CommittedPoint] = {}
            for path in ("path1", "path2"):
                round_id = validated_rounds[path][frequency_key]
                matches = [
                    item
                    for item in points
                    if item.point.path == path
                    and item.point.scan_round == round_id
                    and _same_number(item.point.frequency_ghz, frequency)
                    and item.is_valid_measured_point
                ]
                if len(matches) != 1:
                    raise FormalResultBuildError(
                        "missing_source_round",
                        f"线损 {path}@{frequency_key} 选中轮有效点数量不是 1: {len(matches)}",
                    )
                by_path[path] = matches[0]
            loss1 = _point_number(by_path["path1"].values, "loss_db")
            loss2 = _point_number(by_path["path2"].values, "loss_db")
            profile = calculate_cable_losses(
                Decibels(loss1), Decibels(loss2), driver_enabled=driver_enabled
            )
            losses[frequency_key] = profile.to_mapping()
        return {"cable_losses": losses}

    if stage == STAGE_DRIVER_MAPPING:
        from domain.resume.models import driver_mapping_frequency_round_has_distinct_raw_support

        raw_points: dict[str, list[dict[str, float]]] = {}
        target_mapping: dict[str, list[dict[str, float]]] = {}
        for frequency in sorted(grid.frequencies):
            frequency_key = canonical_frequency_key(frequency)
            round_id = validated_rounds[frequency_key]
            if not driver_mapping_frequency_round_has_distinct_raw_support(
                points,
                frequency_ghz=frequency,
                scan_round=round_id,
                target_inputs_dbm=grid.target_inputs_dbm,
            ):
                raise FormalResultBuildError(
                    "missing_source_round",
                    f"驱放 {frequency_key} 目标命中重复使用原始探测",
                )
            freq_points = [
                item
                for item in points
                if item.point.scan_round == round_id
                and _same_number(item.point.frequency_ghz, frequency)
                and item.is_valid_measured_point
            ]
            raw_rows: list[dict[str, float]] = []
            target_by_power: dict[float, dict[str, float]] = {}
            for item in freq_points:
                values = item.values
                source = _point_number(values, "source_power_dbm")
                output = _point_number(values, "driver_output_power_dbm")
                if item.point.kind == POINT_KIND_DRIVER_RAW:
                    raw_rows.append(
                        {
                            "source_power_dbm": source,
                            "driver_output_power_dbm": output,
                            "gain_db": _point_number(values, "gain_db"),
                        }
                    )
                elif item.point.kind == POINT_KIND_TARGET:
                    target = next(
                        (
                            t
                            for t in grid.target_inputs_dbm
                            if item.point.target_input_dbm is not None
                            and _same_number(item.point.target_input_dbm, t)
                        ),
                        None,
                    )
                    if target is None or any(
                        _same_number(key, target) for key in target_by_power
                    ):
                        raise FormalResultBuildError(
                            "missing_source_round",
                            f"驱放 {frequency_key} 目标点缺失或重复",
                        )
                    target_by_power[target] = {
                        "target_input_power_dbm": float(target),
                        "source_power_dbm": source,
                        "driver_output_power_dbm": output,
                    }
            raw_rows.sort(key=lambda row: row["source_power_dbm"])
            if not raw_rows:
                raise FormalResultBuildError(
                    "missing_source_round", "驱放选中轮缺少原始探测"
                )
            ordered_targets: list[dict[str, float]] = []
            for target in grid.target_inputs_dbm:
                matched_target = next(
                    (key for key in target_by_power if _same_number(key, target)),
                    None,
                )
                if matched_target is None:
                    raise FormalResultBuildError(
                        "missing_source_round",
                        f"驱放 {frequency_key} 目标 {target:g} 未在选中轮覆盖",
                    )
                ordered_targets.append(target_by_power[matched_target])
            raw_points[frequency_key] = raw_rows
            target_mapping[frequency_key] = ordered_targets
        return {"raw_points": raw_points, "target_mapping": target_mapping}

    if stage == STAGE_AMPLIFIER:
        compression_db = _frozen_compression_target_db(config)
        results: dict[str, Any] = {}
        for frequency in sorted(grid.frequencies):
            frequency_key = canonical_frequency_key(frequency)
            round_id = validated_rounds[frequency_key]
            by_power: dict[float, CommittedPoint] = {}
            for item in points:
                if (
                    item.point.scan_round != round_id
                    or not _same_number(item.point.frequency_ghz, frequency)
                    or item.point.kind != POINT_KIND_TARGET
                    or not item.is_counted_valid_point
                ):
                    continue
                matched = next(
                    (
                        power
                        for power in grid.power_points_dbm
                        if item.point.power_dbm is not None
                        and _same_number(item.point.power_dbm, power)
                    ),
                    None,
                )
                if matched is not None:
                    by_power[matched] = item
            ordered_powers = [
                power for power in grid.power_points_dbm if power in by_power
            ]
            if not ordered_powers:
                raise FormalResultBuildError(
                    "missing_source_round", f"主功放 {frequency_key} 选中轮无有效功率点"
                )
            ordered_values = [by_power[power].values for power in ordered_powers]
            input_dut = [
                _point_number(v, "input_power_dut_dbm", "target_input_power_dbm")
                for v in ordered_values
            ]
            output_dut = [_point_number(v, "output_power_dut_dbm") for v in ordered_values]
            gains = [_point_number(v, "gain_db") for v in ordered_values]
            sg_powers = [
                _point_number(v, "sg_power_dbm", "target_input_power_dbm")
                for v in ordered_values
            ]
            dc_powers = [_point_number(v, "dc_power_w", default=0.0) for v in ordered_values]
            efficiencies = [
                _point_number(v, "efficiency_percent", default=0.0)
                for v in ordered_values
            ]
            voltages = [
                dict(v.get("voltages") or {}) if isinstance(v.get("voltages"), Mapping) else {}
                for v in ordered_values
            ]
            currents = [
                dict(v.get("currents") or {}) if isinstance(v.get("currents"), Mapping) else {}
                for v in ordered_values
            ]
            compression_result = calculate_compression_result(
                [Decibels(g) for g in gains],
                [PowerDbm(p) for p in input_dut],
                [PowerDbm(p) for p in output_dut],
                [Percent(e) for e in efficiencies],
                [PowerDbm(p) for p in sg_powers],
                Decibels(compression_db),
                small_gain_points=3,
            )
            cp = compression_result.compression_point
            results[frequency_key] = {
                "compression_type": f"{compression_db:g}dB",
                "compression_point": {
                    "input_power_dbm": cp.input_power.dbm,
                    "output_power_dbm": cp.output_power.dbm,
                    "gain_db": cp.gain.db,
                    "efficiency_percent": cp.efficiency.percent,
                    "compression_db": cp.compression.db,
                    "signal_generator_power_dbm": cp.sg_power.dbm,
                },
                "small_signal_gain_db": compression_result.small_signal_gain.db,
                "sweep_data": {
                    "input_power_dut": input_dut,
                    "output_power_dut": output_dut,
                    "gain": gains,
                    "sg_power": sg_powers,
                    "voltages": voltages,
                    "currents": currents,
                    "dc_power": dc_powers,
                    "efficiency": efficiencies,
                },
                "compression_achieved": bool(compression_result.compression_achieved),
            }
        return {"results": results}

    raise FormalResultBuildError("invalid_stage", f"未知阶段: {stage!r}")


def _normalize_type_data(
    stage: str, type_data: Mapping[str, Any], run_id: str
) -> dict[str, Any]:
    """经正式结果 DTO 归一类型字段，只保留 S4.1 允许写入正文的类型字段集合。"""
    try:
        if stage == STAGE_CABLE_LOSS:
            dto = CableLossMeasurementResult.from_service_payload(
                {"cable_losses": type_data["cable_losses"]}, run_id=run_id
            )
            table = CableLossTable(
                {
                    Frequency.from_document_key(row.frequency_ghz): row.cable_losses
                    for row in dto.points
                }
            )
            return {"cable_losses": table.to_document()}
        if stage == STAGE_DRIVER_MAPPING:
            dto = DriverPowerMappingMeasurementResult.from_service_payload(
                {
                    "raw_points": type_data["raw_points"],
                    "target_mapping": type_data["target_mapping"],
                },
                run_id=run_id,
            )
            return {
                name: dto.result_document()[name]
                for name in _FORMAL_DATA_FIELDS[stage]
            }
        if stage == STAGE_AMPLIFIER:
            # project_formal_data 直接产出文档字段形状（small_signal_gain_db 等），
            # 外部 document 也可能是服务字段形状（small_signal_gain/input_power）。
            sample = next(iter(type_data["results"].values()), None)
            is_document_shape = isinstance(sample, Mapping) and (
                "small_signal_gain_db" in sample
                or isinstance(sample.get("compression_point"), Mapping)
                and "input_power_dbm" in sample["compression_point"]
            )
            if is_document_shape:
                probe = {
                    "measurement_type": "amplifier",
                    "status": "completed",
                    "run_id": run_id,
                    "results": type_data["results"],
                }
                dto_amp = measurement_result_from_document(probe)
            else:
                dto_amp = AmplifierMeasurementResult.from_service_payload(
                    {"results": type_data["results"]}, run_id=run_id
                )
            assert isinstance(dto_amp, AmplifierMeasurementResult)
            return {"results": dto_amp.result_document()["results"]}
    except KeyError as error:
        raise FormalResultBuildError(
            "invalid_document", f"document 缺少类型字段: {error}"
        ) from error
    except (TypeError, ValueError) as error:
        raise FormalResultBuildError("invalid_document", str(error)) from error
    raise FormalResultBuildError("invalid_stage", f"未知阶段: {stage!r}")


# ---------------------------------------------------------------------------
# 正式结果唯一构造入口
# ---------------------------------------------------------------------------


def _validate_task_metadata(task: Mapping[str, Any]) -> None:
    required = (
        "stage_task_id",
        "run_id",
        "stage",
        "created_at",
        "measurement_type",
        "formal_result_schema_version",
        "formal_result_status",
    )
    for key in required:
        value = task.get(key)
        if not isinstance(value, str) or not value.strip():
            raise FormalResultBuildError("fixed_metadata_conflict", f"task.{key} 缺失或非法")
    stage_task_id = str(task["stage_task_id"])
    run_id, stage = parse_stage_task_id(stage_task_id)
    if (
        stage_task_id != f"{run_id}:{stage}"
        or task["run_id"] != run_id
        or task["stage"] != stage
        or stage not in STAGE_SPECS
        or task["measurement_type"] != measurement_type_for_stage(stage)
        or task["formal_result_schema_version"] != formal_result_schema_for_stage(stage)
        or task["formal_result_status"] != FORMAL_RESULT_STATUS_COMPLETED
    ):
        raise FormalResultBuildError(
            "fixed_metadata_conflict", "阶段任务固定身份/类型/schema/状态不自洽"
        )
    try:
        validate_run_id_for_resume(run_id)
    except (ValueError, ResumeContractError) as error:
        raise FormalResultBuildError(
            "fixed_metadata_conflict", f"容器 run_id 非法: {error}"
        ) from error
    created_at = str(task["created_at"])
    # UTC RFC3339 固定秒级格式（与 schema GLOB 一致）。
    if (
        len(created_at) != 20
        or not created_at.endswith("Z")
        or created_at[4] != "-"
        or created_at[7] != "-"
        or created_at[10] != "T"
        or created_at[13] != ":"
        or created_at[16] != ":"
        or not created_at[:4].isdigit()
        or not created_at[5:7].isdigit()
        or not created_at[8:10].isdigit()
        or not created_at[11:13].isdigit()
        or not created_at[14:16].isdigit()
        or not created_at[17:19].isdigit()
    ):
        raise FormalResultBuildError(
            "fixed_metadata_conflict", f"created_at 不是 UTC RFC3339 固定字符串: {created_at!r}"
        )


def build_formal_result(
    snapshot: Mapping[str, Any],
    document: Mapping[str, Any] | None = None,
) -> FormalResultPlan:
    """从目标阶段固定元数据与有效点构建正式结果正文/摘要/身份。

    - 当传入 ``snapshot['points']``/``snapshot['selected_points']`` 且没有直接给出
      ``point_entries`` 时，按 ``source_rounds`` 与 ``grid`` 投影有效点；
    - ``document=None`` 时类型数据字段由 ``project_formal_data`` 直接从选中持久点重建；
      传入 ``document`` 时仅采用该阶段允许的类型数据字段，公共字段一律来自目标阶段行。
    """
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("task"), Mapping):
        raise FormalResultBuildError("fixed_metadata_conflict", "snapshot.task 缺失")
    task = snapshot["task"]
    _validate_task_metadata(task)
    stage = str(task["stage"])
    stage_task_id = str(task["stage_task_id"])

    source_rounds_input = snapshot.get("source_rounds")
    selected_points = snapshot.get("selected_points")
    if selected_points is None:
        selected_points = snapshot.get("points")
    if source_rounds_input is None and "rounds" in snapshot and selected_points is not None:
        try:
            source_rounds_input, derived_points = select_formal_source_rounds(
                stage,
                snapshot.get("grid"),
                snapshot["rounds"],
                selected_points,
                markers_by_round=snapshot.get("markers_by_round"),
                protection=snapshot.get("protection"),
            )
            selected_points = derived_points
        except SourceRoundSelectionError as error:
            raise FormalResultBuildError(error.reason_code, str(error)) from error

    source_rounds = validate_source_rounds(
        stage, source_rounds_input, grid=_grid_object_or_none(snapshot.get("grid"))
    )
    source_rounds_digest = sha256_hex(canonical_json_bytes(source_rounds))

    if snapshot.get("point_entries"):
        raw_entries = snapshot["point_entries"]
    elif selected_points is not None and isinstance(
        snapshot.get("grid"), PlannedMeasurementGrid
    ):
        raw_entries = project_point_entries(
            stage, snapshot["grid"], tuple(selected_points), source_rounds
        )
    else:
        raise FormalResultBuildError("invalid_point_entry", "缺少 point_entries 输入")
    entries = _canonicalize_point_entries(raw_entries, snapshot.get("grid"))
    if not entries:
        raise FormalResultBuildError("invalid_point_entry", "有效正式点 entries 为空")

    points_payload = {
        "stage_task_id": stage_task_id,
        "measurement_type": str(task["measurement_type"]),
        "stage": stage,
        "entries": entries,
    }
    if set(points_payload) != POINTS_DIGEST_FIELDS:  # pragma: no cover - 常量自检
        raise AssertionError("points_digest 字段集漂移")
    points_digest = sha256_hex(canonical_json_bytes(points_payload))
    measurement_id = compute_measurement_id(
        stage_task_id, stage, source_rounds_digest, points_digest
    )

    if document is None:
        grid_obj = snapshot.get("grid")
        if not isinstance(grid_obj, PlannedMeasurementGrid):
            raise FormalResultBuildError(
                "incomplete_point_values", "从持久点重建正文需要冻结 PlannedMeasurementGrid"
            )
        if selected_points is None:
            raise FormalResultBuildError(
                "incomplete_point_values", "从持久点重建正文需要 selected_points"
            )
        config = snapshot.get("config")
        if config is None:
            config = snapshot.get("frozen_config")
        raw_type_data = project_formal_data(
            stage,
            grid_obj,
            source_rounds,
            tuple(selected_points),
            config=config if isinstance(config, Mapping) else None,
        )
    else:
        if not isinstance(document, Mapping):
            raise FormalResultBuildError("invalid_document", "document 必须是映射")
        if document.get("status") is not None and document.get("status") != "completed":
            raise FormalResultBuildError(
                "fixed_metadata_conflict",
                f"输入 document 状态非 completed: {document.get('status')!r}",
            )
        if document.get("run_id") is not None and document["run_id"] != task["run_id"]:
            raise FormalResultBuildError(
                "fixed_metadata_conflict", "输入 document.run_id 与目标阶段任务行不一致"
            )
        if (
            document.get("measurement_type") is not None
            and document["measurement_type"] != task["measurement_type"]
        ):
            raise FormalResultBuildError(
                "fixed_metadata_conflict", "输入 document.measurement_type 与阶段不符"
            )
        allowed_data_fields = _FORMAL_DATA_FIELDS[stage]
        missing_fields = [name for name in allowed_data_fields if name not in document]
        if missing_fields:
            raise FormalResultBuildError(
                "invalid_document", "document 缺少类型字段: " + ", ".join(missing_fields)
            )
        raw_type_data = {name: document[name] for name in allowed_data_fields}

    type_data = _normalize_type_data(stage, raw_type_data, str(task["run_id"]))

    formal_document = dict(type_data)
    formal_document.update(
        {
            "measurement_type": str(task["measurement_type"]),
            "status": str(task["formal_result_status"]),
            "run_id": str(task["run_id"]),
            "measurement_id": measurement_id,
            "created_at": str(task["created_at"]),
            "schema_version": str(task["formal_result_schema_version"]),
        }
    )
    normalized_document = normalize_canonical_value(formal_document)
    try:
        dto = measurement_result_from_document(normalized_document)
        require_measurement_identity(dto)
    except (TypeError, ValueError) as error:
        raise FormalResultBuildError("invalid_document", str(error)) from error
    body = canonical_json_bytes(normalized_document)
    return FormalResultPlan(
        document=normalized_document,
        body=body,
        measurement_id=measurement_id,
        source_rounds=source_rounds,
        source_rounds_digest=source_rounds_digest,
        points_digest=points_digest,
        planned_sha256=sha256_hex(body),
        size_bytes=len(body),
    )


def _grid_object_or_none(value: Any) -> PlannedMeasurementGrid | None:
    return value if isinstance(value, PlannedMeasurementGrid) else None


__all__ = [
    "ENTRY_FIELDS",
    "INTENT_FIXED_METADATA_FIELDS",
    "INTENT_PRECOMPUTED_FIELDS",
    "LOGICAL_KINDS",
    "POINTS_DIGEST_FIELDS",
    "FormalResultBuildError",
    "FormalResultPlan",
    "SourceRoundSelectionError",
    "build_formal_result",
    "canonical_frequency_key",
    "canonical_json_bytes",
    "compute_measurement_id",
    "normalize_canonical_value",
    "project_formal_data",
    "project_point_entries",
    "result_path_for",
    "select_formal_source_rounds",
    "sha256_hex",
    "staging_path_for",
    "validate_source_rounds",
]
