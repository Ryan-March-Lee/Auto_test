"""驱动映射测量服务的硬件执行与结果装配。

PG-04 G1 把驱动映射从通用 ``services.py`` 迁到独立模块：本模块只保留硬件动作、
取消边界、诊断快照与清理记录，搜索决策和失败快照的纯构造分别由
:mod:`application.measurements.driver_mapping_search` 与
:mod:`application.measurements.driver_mapping_diagnostics` 提供；能力校验、取消
等待、事件发布与结构化清理记录由 :mod:`application.measurements.service_base`
提供。

设备能力边界：服务在构造阶段按实际使用的方法校验
``MeasurementInstrumentPort`` 能力（信号通路、驱动电源），能力不足时立刻抛
:class:`application.ports.measurement_instrument.InstrumentCapabilityError`，不接受
未声明的动态设备对象，也不会在测量途中才发现缺失方法。

安全清理边界：服务只保存注入的测量会话协议，由组装层把具体设备安全流程适配成
``SafetyCleanupPort``。application 不导入 ``instrument.flow`` 的具体实现；每次清理
都会产生结构化 ``CleanupRecord``，清理失败时以 ``SafetyCleanupError`` 携带记录抛出，
作为明确的运行终态。

单位边界：服务只把配置与输入文档当作**字符串/JSON 边界**，在构造或每次扫描前
转换成 :mod:`domain.measurement.values` 的值对象（``Frequency`` / ``Decibels`` /
``PowerDbm`` / ``PowerWatt`` / ``Percent``），计算完成后只把数值写回结果文档，
不再向纯计算函数传递裸浮点数。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from application.dto.measurement_events import RealtimeDataEvent
from application.dto.resume import DeliveryTransitionRequest
from application.errors import MeasurementError
from application.ports.resume_store import ResumeStoreError
from application.resume.checkpoint import PointCommitAdapter
from application.dto.amplifier_inputs import (
    AmplifierInputError,
    PowerScanSchedule,
    PowerSweep,
    target_input_power_grid,
)
from application.measurements.cleanup import (
    finish_cleanup_with_events,
    finish_local_action,
)
from application.measurements.driver_mapping_diagnostics import (
    DriverMappingDiagnosticContext,
    build_failure_snapshot,
    copy_failure_snapshot,
)
from application.measurements.driver_mapping_search import (
    DRIVER_MAPPING_HIT_TOLERANCE_DB,
    DRIVER_MAPPING_SOURCE_EPSILON_DB,
    DRIVER_MAPPING_SOURCE_MAX_DBM,
    DRIVER_MAPPING_SOURCE_MIN_DBM,
    DriverMappingProbe,
    DriverMappingSearchExhausted,
    SourceSearchDecision,
    find_unused_hit,
    search_target,
)
from application.measurements.service_base import (
    DEFAULT_MEASUREMENT_SPAN_MHZ,
    _Service,
    _loss_table,
    _mapping_config,
    _publish,
)
from application.measurements.timing import DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S
from domain.measurement.calculations import compensate_driver_output_power
from domain.measurement.values import (
    Decibels,
    Frequency,
    PowerDbm,
)
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    STAGE_DRIVER_MAPPING,
    CommittedPoint,
    CompletionMarkers,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    ResumeContractError,
    ScanRound,
    ScanRoundStatus,
    TaskDeliveryStatus,
    build_stage_task_id,
    driver_mapping_frequency_round_has_distinct_raw_support,
    evaluate_measurement_completion,
    parse_stage_task_id,
    select_driver_mapping_formal_rounds,
)
from application.ports.measurement_instrument import (
    DRIVER_POWER_CAPABILITIES,
    SIGNAL_MEASUREMENT_CAPABILITIES,
    MeasurementInstrumentPort,
)


logger = logging.getLogger("pa_auto_test." + __name__)

# 驱动映射逐点归档正文键（全部是有限数值；S2.3 冻结）。
VALUE_SOURCE_POWER_DBM = "source_power_dbm"
VALUE_DRIVER_OUTPUT_POWER_DBM = "driver_output_power_dbm"
VALUE_GAIN_DB = "gain_db"
VALUE_ANALYZER_RAW_DBM = "analyzer_raw_dbm"
VALUE_TARGET_INPUT_POWER_DBM = "target_input_power_dbm"

# 驱动映射扫描的收敛与安全边界。
#
# 起点公式：最低目标输入 - 驱动功放预估增益 - 安全余量。扫描在
# 该起点向上自适应推进；源功率无论起点推算结果如何都不得越过硬件可设范围。
DRIVER_MAPPING_SAFETY_MARGIN_DB = 10.0
DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET = 32


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same_number(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
        return False
    return abs(float(left) - float(right)) <= 1e-9


def _finite_number_value(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MeasurementError(f"驱动映射归档字段 {label} 必须是有限数值，收到 {value!r}")
    try:
        number = float(value)
    except OverflowError as error:
        raise MeasurementError(
            f"驱动映射归档字段 {label} 必须是有限数值，收到 {value!r}"
        ) from error
    if not math.isfinite(number):
        raise MeasurementError(f"驱动映射归档字段 {label} 必须是有限数值，收到 {value!r}")
    return number


@dataclass(frozen=True)
class _DriverMappingPlan:
    mode: str  # "run" | "complete_existing" | "finalize_existing"
    frequency_rounds: tuple[tuple[Frequency, int], ...] = ()


def _same_number_tuple(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
    if len(left) != len(right):
        return False
    return all(_same_number(a, b) for a, b in zip(left, right))


def _same_frequency_tuple(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
    return _same_number_tuple(left, right)


def _same_target_tuple(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
    return _same_number_tuple(left, right)


class DriverMappingError(MeasurementError):
    """驱动映射扫描无法在源功率范围内为某个目标取得实测命中点。"""



def _config_number(config: Mapping[str, Any], key: str, label: str) -> float:
    """读取驱动映射必需的有限数值配置；缺失/非数值在硬件动作前失败。"""
    value = config.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"驱动映射配置缺少有效的{label}: {key}")
    try:
        number = float(value)
    except OverflowError as error:
        raise ValueError(f"驱动映射配置的{label}必须是有限数值: {key}={value!r}") from error
    if not math.isfinite(number):
        raise ValueError(f"驱动映射配置的{label}必须是有限数值: {key}={value!r}")
    return number


def _normalize_scan_round(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 2**63 - 1:
        raise MeasurementError(f"驱动映射扫描轮次必须是 1 到 2^63-1 的整数，收到 {value!r}")
    return value


def _configured_frequencies(config: Mapping[str, Any]) -> tuple[float, ...]:
    values = config.get("test_frequencies")
    if not isinstance(values, (list, tuple)):
        raise ValueError("驱动映射配置的 test_frequencies 必须是数值序列")
    frequencies: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"驱动映射配置的频点必须是有限数值: {value!r}"
            )
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError(
                f"驱动映射配置的频点必须是有限数值: {value!r}"
            ) from error
        if not math.isfinite(number):
            raise ValueError(f"驱动映射配置的频点必须是有限数值: {value!r}")
        frequencies.append(number)
    return tuple(frequencies)


def _power_scan_schedule(config: Mapping[str, Any]) -> PowerScanSchedule:
    """把驱动映射配置的 ``signal_source.power_scan_plans`` 收敛为计划集合。

    驱动映射的目标网格与配置页预览、主功放正式输入共用
    :func:`target_input_power_grid`，因此这里只负责把内部映射配置逐段读成
    :class:`PowerSweep`，不另写点位算法。列表顺序就是执行顺序；空列表、非列表、
    非对象元素以及段内非数值都在构造阶段失败，不会带着猜测值打开仪器。

    正式运行配置由 :func:`application.measurements.driver_mapping._service_config`
    从 1.2 ``TestPlan.power_scan_plans`` 生成，不再写旧单段标量；这里只接受计划
    列表，避免“有列表却仍沿旧标量”的第二来源。
    """
    source = config.get("signal_source")
    if not isinstance(source, MappingABC):
        raise ValueError("驱动映射配置缺少 signal_source 功率扫描计划")
    plans = source.get("power_scan_plans")
    if not isinstance(plans, (list, tuple)):
        raise ValueError(
            "驱动映射配置缺少 signal_source.power_scan_plans 列表："
            "目标网格必须来自 DUT 功率扫描计划"
        )
    if not plans:
        raise ValueError(
            "驱动映射配置的 signal_source.power_scan_plans 至少要有一段计划"
        )
    sweeps: list[PowerSweep] = []
    for index, item in enumerate(plans):
        path = f"signal_source.power_scan_plans[{index}]"
        if not isinstance(item, MappingABC):
            raise ValueError(
                f"驱动映射配置的 {path} 必须是 "
                "{start_power, step, stop_power} 对象"
            )
        try:
            sweeps.append(
                PowerSweep(
                    start=PowerDbm(
                        _config_number(item, "start_power", f"{path} 起始功率")
                    ),
                    stop=PowerDbm(
                        _config_number(item, "stop_power", f"{path} 终止功率")
                    ),
                    step=Decibels(
                        _config_number(item, "step", f"{path} 步进")
                    ),
                )
            )
        except AmplifierInputError as error:
            # 单段参数关系错误本身不带计划下标；补上配置页使用的路径，硬件动作前
            # 的失败信息才能直接对应到具体计划行。
            raise ValueError(f"{path} {error}") from error
    return PowerScanSchedule(plans=tuple(sweeps))


class DriverPowerMappingService(_Service):
    """自适应测量驱放曲线，为每个目标输入功率找到独立实测命中点。

    起点与推进规则：

    - 每个频点从 ``最低目标输入 - 预估增益 - 10 dB`` 起步（源功率始终限制在
      -100 dBm 与“驱放最大输入功率/信号源硬件上限”的较小值之间）；
    - 依据当前实测输出与目标的误差调整源功率，接近目标时步长自然收缩；
    - 已形成目标两侧区间后改用区间二分，不再按固定步长扫完整范围；
    - 每个目标要求一次独立实测输出落在 ±0.2 dB 内，已命中读数不会再次分配给
      另一个目标；目标间隔小于容差时仍会新测一个源功率；
    - 每个目标有固定测量上限；到界、无有效进展或达到上限仍未命中时直接失败，
      不返回可供正式测试使用的完整映射；
    - 停止请求在测量返回、命中分配和完整结果提交三个边界都会生效，被取消的频点
      不计入完整映射。

    结果包含两层：``raw_points`` 保留每一次实测（审计用），``target_mapping`` 按
    目标 DUT 输入功率给出正式测试消费的目标表。目标表的每一行都直接来自该目标的
    独立实测命中点，因此目标网格必定被完整覆盖，也不会出现外推；主键始终是目标
    DUT 输入功率，计划编号不会进入结果 schema。
    """

    measurement_type = "driver_power_mapping"
    default_settle_delay_s = DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S

    def __init__(self, config: Mapping[str, Any], instrument: MeasurementInstrumentPort,
                 loss_data: Mapping[str, Any], *, stage_task_id: str | None = None,
                 resume_store: Any | None = None,
                 grid: PlannedMeasurementGrid | None = None,
                 **kwargs: Any):
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        super().__init__(_mapping_config(config), instrument, **kwargs)
        # 输入文档在构造阶段收敛为值对象：缺失频率、未知字段或非数值在硬件动作前失败。
        # 服务只保留解析后的表，不再同时持有原始文档副本。
        self.loss_table = _loss_table(loss_data)
        self.attenuator_value = Decibels.parse(config["attenuator"]["type"])
        self.gain_estimate = Decibels(
            _config_number(config, "driver_gain_estimate_db", "驱动功放预估增益")
        )
        # 驱放最大输入是信号源输出设定值的硬上限：搜索起点、推进候选与初始占位
        # 功率都必须落在它以下。配置值高于信号源硬件上限时取硬件上限；低于最小
        # 可设功率时没有任何合法源功率，构造阶段直接失败。
        self.driver_max_input_power = PowerDbm(
            _config_number(config, "driver_max_input_power", "驱放最大输入功率")
        )
        if self.driver_max_input_power.dbm < DRIVER_MAPPING_SOURCE_MIN_DBM:
            raise ValueError(
                "驱放最大输入功率不能低于信号源最小可设功率："
                f"{self.driver_max_input_power.dbm:g} dBm < "
                f"{DRIVER_MAPPING_SOURCE_MIN_DBM:g} dBm"
            )
        self.source_power_max_dbm = min(
            DRIVER_MAPPING_SOURCE_MAX_DBM, self.driver_max_input_power.dbm
        )
        # 目标网格与主功放正式测试共用同一个纯计算入口：扫描结束与 DUT 最大输入取
        # 较小值，非整步上限补入最后一点。
        self.target_powers = self._target_powers(config)
        # 每个完整频点的原始映射点；停止时只保存已经完整扫完的频点。
        self._mapping: dict[str, list[dict[str, float]]] = {}
        self._diagnostic_failure: dict[str, Any] | None = None
        self._round_started_at = _utc_now_text()

        # S2.3 可选逐点续测接入：缺省不注入时完全沿用旧执行路径与结果。
        self._resume_store = resume_store
        self._stage_task_id: str | None = None
        self._reported_storage_errors: list[ResumeStoreError] = []
        self._grid: PlannedMeasurementGrid | None = None
        self._resume_enabled = False
        checkpoint = self.checkpoint
        adapter_stage_id = (
            getattr(checkpoint, "stage_task_id", None)
            if checkpoint is not None
            else None
        )
        resolved_stage_id = stage_task_id or adapter_stage_id
        if stage_task_id is not None:
            self._validate_stage_id(stage_task_id)
            run_id_part, _ = parse_stage_task_id(stage_task_id)
            if run_id_part != self.run_id:
                raise ValueError(
                    f"stage_task_id 的运行容器 {run_id_part!r} 与服务 run_id {self.run_id!r} 不一致"
                )
            if adapter_stage_id is not None and adapter_stage_id != stage_task_id:
                raise ValueError(
                    f"checkpoint 固定 stage_task_id {adapter_stage_id!r} 与 {stage_task_id!r} 不一致"
                )
        elif adapter_stage_id is not None:
            self._validate_stage_id(adapter_stage_id)
            run_id_part, _ = parse_stage_task_id(adapter_stage_id)
            if run_id_part != self.run_id:
                raise ValueError(
                    f"checkpoint 固定 stage_task_id {adapter_stage_id!r} 不属于本运行 {self.run_id!r}"
                )
        elif resume_store is not None or grid is not None:
            resolved_stage_id = build_stage_task_id(
                self.run_id, STAGE_DRIVER_MAPPING
            )

        if resolved_stage_id is not None:
            self._validate_stage_id(resolved_stage_id)
            self._stage_task_id = resolved_stage_id
            configured_freqs = _configured_frequencies(self.config)
            configured_targets = tuple(target.dbm for target in self.target_powers)
            if grid is not None:
                if not isinstance(grid, PlannedMeasurementGrid):
                    raise TypeError("grid 必须是 PlannedMeasurementGrid")
                if (
                    grid.stage_task_id != resolved_stage_id
                    or grid.stage != STAGE_DRIVER_MAPPING
                ):
                    raise ValueError("grid 必须属于本驱放映射阶段任务")
                if not _same_frequency_tuple(grid.frequencies, configured_freqs):
                    raise ValueError("冻结网格频率计划与服务配置 test_frequencies 不一致")
                if not _same_target_tuple(grid.target_inputs_dbm, configured_targets):
                    raise ValueError("冻结网格目标输入功率网格与服务配置不一致")
                self._grid = grid
            else:
                self._grid = PlannedMeasurementGrid(
                    stage_task_id=resolved_stage_id,
                    stage=STAGE_DRIVER_MAPPING,
                    frequencies=configured_freqs,
                    target_inputs_dbm=configured_targets,
                )

            if (
                checkpoint is None
                and resume_store is not None
                and not self._store_is_read_only(resume_store)
            ):
                if callable(getattr(resume_store, "commit_point", None)):
                    checkpoint = PointCommitAdapter(
                        resume_store,
                        stage_task_id=resolved_stage_id,
                        event_sink=self.event_sink,
                        request_safety_shutdown=self.request_safety_shutdown,
                        cancellation_token=self.cancellation_token,
                        progress_stage="scan",
                        realtime_measurement=self.measurement_type,
                    )
                    self.checkpoint = checkpoint

            if self._resume_store is None and checkpoint is not None:
                candidate_store = getattr(checkpoint, "_store", None)
                if callable(getattr(candidate_store, "read_summary", None)) and callable(
                    getattr(candidate_store, "read_progress", None)
                ):
                    self._resume_store = candidate_store

            if self._resume_store is not None and callable(
                getattr(self._resume_store, "read_summary", None)
            ):
                try:
                    summary = self._resume_store.read_summary(self._stage_task_id)
                except ResumeStoreError as error:
                    self._report_storage_failure(error)
                    raise
                if (
                    summary.identity.run_id != self.run_id
                    or summary.stage != STAGE_DRIVER_MAPPING
                ):
                    raise ValueError("存档阶段任务身份与当前服务 run_id/stage 不一致")
                if summary.progress.planned_points_total != self._grid.planned_points_total:
                    raise ValueError("冻结网格计划点数与存档进度计划总数不一致")

            self._resume_enabled = (
                self._grid is not None
                and self._resume_store is not None
                and callable(getattr(self._resume_store, "read_progress", None))
                and callable(getattr(self._resume_store, "load_task", None))
            )

    @staticmethod
    def _validate_stage_id(stage_task_id: Any) -> None:
        if not isinstance(stage_task_id, str) or not stage_task_id:
            raise ValueError("stage_task_id 必须是非空字符串")
        _run_id, stage = parse_stage_task_id(stage_task_id)
        if stage != STAGE_DRIVER_MAPPING:
            raise ValueError(
                f"stage_task_id 阶段必须是 driver_mapping，收到 {stage!r}"
            )

    @staticmethod
    def _store_is_read_only(store: Any) -> bool:
        flag = getattr(store, "read_only", False)
        value = flag() if callable(flag) else flag
        return bool(value)

    @property
    def stage_task_id(self) -> str | None:
        return self._stage_task_id

    @property
    def grid(self) -> PlannedMeasurementGrid | None:
        return self._grid

    @property
    def resume_enabled(self) -> bool:
        return self._resume_enabled

    @staticmethod
    def _target_powers(config: Mapping[str, Any]) -> tuple[PowerDbm, ...]:
        """配置计划 -> 全部频点共用的目标 DUT 输入功率网格。

        每个频点都复用构造期算出的同一份 ``target_powers``：段数、顺序、公共边界
        去重和 DUT 上限截断都只发生一次，不会因为频点不同而漂移。空档/重叠由共享
        入口拒绝，因此不会带着不完整的计划进入硬件动作。
        """
        schedule = _power_scan_schedule(config)
        limit = PowerDbm(
            _config_number(config, "max_dut_input_power", "DUT 最大输入功率")
        )
        return target_input_power_grid(schedule, limit)

    def partial_payload(self) -> dict[str, Any]:
        """返回已经完整扫完的驱动映射频点（原始实测点）。

        停止路径只保存审计数据，不生成目标表：只有完整覆盖全部目标点的映射才能
        作为正式输入，避免把“部分频点”伪装成可执行的目标网格。启用续测存档时从
        库内已完整覆盖目标网格的频次扫描重建，失败诊断 JSON 不能替代存档。
        """
        if self._resume_enabled and self._resume_store is not None and self._grid is not None:
            completed = self._completed_frequency_rounds(self._load_detail())
            raw_points: dict[str, list[dict[str, float]]] = {}
            for frequency in self._grid.frequencies:
                round_number = completed.get(float(frequency))
                if round_number is None:
                    continue
                key = Frequency.from_ghz(float(frequency)).key
                raw_points[key] = self._raw_rows_for_frequency(
                    float(frequency), round_number
                )
            return {"raw_points": raw_points}
        return {
            "raw_points": {
                key: [dict(point) for point in points]
                for key, points in self._mapping.items()
            }
        }

    def is_formal_result_complete(self) -> bool:
        """持久事实是否覆盖全部频点的完整目标网格（可在保存正式结果前核验）。"""
        if not self._resume_enabled or self._grid is None or self._resume_store is None:
            return False
        try:
            self._build_formal_payload_from_detail(self._load_detail())
        except ResumeStoreError as error:
            self._report_storage_failure(error)
            raise
        except (MeasurementError, ValueError):
            return False
        return True

    def diagnostic_failure_payload(self) -> dict[str, Any] | None:
        """返回最近一次驱动映射搜索失败的现场快照（调用方可安全修改的副本）。"""
        if self._diagnostic_failure is None:
            return None
        return copy_failure_snapshot(self._diagnostic_failure)

    @classmethod
    def required_capabilities(cls, config: Mapping[str, Any]) -> tuple[str, ...]:
        return SIGNAL_MEASUREMENT_CAPABILITIES + DRIVER_POWER_CAPABILITIES

    def run(self) -> dict[str, Any]:
        # 诊断快照只属于本次执行的搜索失败；复用服务重新运行或在下一次执行的构造
        # 阶段失败时，不能把上一轮的探测现场当成当前失败保存。
        self._diagnostic_failure = None
        if self._resume_enabled:
            return self._run_resumable()
        return self._run_legacy()

    def _run_legacy(self) -> dict[str, Any]:
        mapping = self._mapping
        # 目标表只登记完整扫完的频点；键是目标 DUT 输入功率，不是源功率。
        target_mapping: dict[str, list[dict[str, float]]] = {}
        try:
            # 停止请求优先于任何设备动作：已经取消的运行不再给驱放上电。
            self._check_cancelled()
            frequencies = tuple(
                Frequency.from_ghz(value)
                for value in _configured_frequencies(self.config)
            )
            self.inst_ctrl.setup_driver_amplifier_power()
            self.inst_ctrl.power_on_driver()
            for frequency_index, frequency in enumerate(frequencies):
                self._check_cancelled()
                raw_rows, target_rows = self._measure_frequency(
                    frequency,
                    frequency_index=frequency_index,
                    frequency_count=len(frequencies),
                )
                # 两个视图同进同退：一个频点只有完整覆盖全部目标后才会被登记，
                # 取消或失败不会留下“有原始点但没有目标表”的半成品。
                mapping[frequency.key] = raw_rows
                target_mapping[frequency.key] = target_rows
            # 提交完整结果前的最后一道门：最后一个频点完成后到达的停止请求不能被
            # 当成正常完成，映射不得进入正式测试输入。
            self._check_cancelled()
            result = {
                "raw_points": {
                    key: [dict(point) for point in points]
                    for key, points in mapping.items()
                },
                "target_mapping": {
                    key: [dict(point) for point in points]
                    for key, points in target_mapping.items()
                },
            }
            self._save(result)
            return result
        finally:
            self._finish_run_cleanup()

    def _finish_run_cleanup(self) -> None:
        """统一收口驱动电源与测量资源安全清理，保持失败/取消同样留痕。"""
        finish_cleanup_with_events(
            lambda: self._cleanup(power_cleanup=self.inst_ctrl.power_off_driver),
            events=self.cleanup_events,
            run_id=self.run_id,
            stage="driver_mapping",
            operation_id=self.cleanup_operation_id,
            reason="driver_mapping_cleanup",
        )

    # -- S2.3 逐点探测/目标命中提交、轮次与恢复视图 -----------------------

    def _read_progress(self) -> ProgressSnapshot:
        assert self._resume_store is not None and self._stage_task_id is not None
        return self._resume_store.read_progress(self._stage_task_id)

    def _load_detail(self) -> Any:
        assert self._resume_store is not None and self._stage_task_id is not None
        return self._resume_store.load_task(self._stage_task_id)

    def _grid_frequencies(self) -> tuple[float, ...]:
        assert self._grid is not None
        return tuple(float(value) for value in self._grid.frequencies)

    def _grid_targets(self) -> tuple[float, ...]:
        assert self._grid is not None
        return tuple(float(value) for value in self._grid.target_inputs_dbm)

    def _require_resume_ready(self) -> None:
        if (
            not self._resume_enabled
            or self._resume_store is None
            or self._stage_task_id is None
            or self._grid is None
        ):
            raise MeasurementError("驱动映射续测存档未启用，无法提交逐点事实")
        if self.checkpoint is None:
            raise MeasurementError("当前驱动映射服务没有可写入的逐点提交适配器（只读存档）")

    def _normalize_frequency(self, frequency: Any) -> float:
        if isinstance(frequency, bool) or not isinstance(frequency, (int, float)):
            raise MeasurementError(f"驱动映射频点必须是数值，收到 {frequency!r}")
        try:
            value = float(frequency)
        except OverflowError as error:
            raise MeasurementError(
                f"驱动映射频点必须是有限数值，收到 {frequency!r}"
            ) from error
        if not math.isfinite(value):
            raise MeasurementError(f"驱动映射频点必须是有限数值，收到 {frequency!r}")
        for grid_frequency in self._grid_frequencies():
            if _same_number(value, grid_frequency):
                return grid_frequency
        raise ValueError(f"频点 {frequency} 不在冻结驱放映射计划内")

    def _normalize_target(self, target_input_dbm: Any) -> float:
        if isinstance(target_input_dbm, bool) or not isinstance(target_input_dbm, (int, float)):
            raise MeasurementError(f"驱动映射目标输入功率必须是数值，收到 {target_input_dbm!r}")
        try:
            value = float(target_input_dbm)
        except OverflowError as error:
            raise MeasurementError(
                f"驱动映射目标输入功率必须是有限数值，收到 {target_input_dbm!r}"
            ) from error
        if not math.isfinite(value):
            raise MeasurementError(f"驱动映射目标输入功率必须是有限数值，收到 {target_input_dbm!r}")
        for grid_target in self._grid_targets():
            if _same_number(value, grid_target):
                return grid_target
        raise ValueError(f"目标输入功率 {target_input_dbm} 不在冻结驱放映射目标网格内")

    def _target_point_map(
        self, detail: Any, round_number: int
    ) -> dict[tuple[float, float], CommittedPoint]:
        grid_freqs = self._grid_frequencies()
        grid_targets = self._grid_targets()
        points: dict[tuple[float, float], CommittedPoint] = {}
        for point in detail.points:
            identity = point.point
            if (
                identity.kind != POINT_KIND_TARGET
                or identity.scan_round != round_number
                or not point.is_valid_measured_point
            ):
                continue
            matched_freq = next(
                (
                    value
                    for value in grid_freqs
                    if _same_number(identity.frequency_ghz, value)
                ),
                None,
            )
            matched_target = next(
                (
                    value
                    for value in grid_targets
                    if identity.target_input_dbm is not None
                    and _same_number(identity.target_input_dbm, value)
                ),
                None,
            )
            if matched_freq is None or matched_target is None:
                continue
            points[(matched_freq, matched_target)] = point
        return points

    def _detail_target_keys(
        self, detail: Any, round_number: int
    ) -> set[tuple[float, float]]:
        return set(self._target_point_map(detail, round_number))

    def _completed_frequency_rounds(self, detail: Any) -> dict[float, int]:
        """每个频点在库内最新完整覆盖目标网格的非保护扫描轮次。

        领域判据按冻结目标网格逐频点独立核验：只取包含有效点的最新非保护轮次，
        要求该轮同轮覆盖全部目标输入且存在同轮有效 raw probe；不向旧完整/残缺轮
        回退拼接。当前轮进度概览与按频点跨轮正式结果选择是两种不同语义。
        """
        assert self._grid is not None
        selected = select_driver_mapping_formal_rounds(
            detail.rounds,
            detail.points,
            self._grid,
            require_all_frequencies=False,
        )
        return {
            frequency: item.scan_round for frequency, item in selected.items()
        }

    def _all_frequencies_complete(self, detail: Any) -> bool:
        assert self._grid is not None
        try:
            select_driver_mapping_formal_rounds(
                detail.rounds, detail.points, self._grid
            )
        except ResumeContractError:
            return False
        return True

    def _build_markers_from_target_keys(
        self,
        target_keys: set[tuple[float, float]],
        round_number: int,
    ) -> CompletionMarkers:
        assert self._stage_task_id is not None and self._grid is not None
        grid_freqs = self._grid_frequencies()
        grid_targets = self._grid_targets()
        ordered_targets = tuple(
            (frequency, target)
            for frequency in grid_freqs
            for target in grid_targets
            if (frequency, target) in target_keys
        )
        completed_frequencies = tuple(
            frequency
            for frequency in grid_freqs
            if all(
                (frequency, target) in target_keys for target in grid_targets
            )
        )
        return CompletionMarkers(
            stage_task_id=self._stage_task_id,
            scan_round=round_number,
            completed_frequencies=completed_frequencies,
            completed_target_points=ordered_targets,
        )

    def _build_scan_round(
        self,
        round_number: int,
        completed_requested: bool,
        *,
        detail: Any | None = None,
    ) -> ScanRound:
        assert self._stage_task_id is not None
        loaded = detail if detail is not None else self._load_detail()
        existing = next(
            (item for item in loaded.rounds if item.scan_round == round_number),
            None,
        )
        if existing is not None:
            if existing.status is ScanRoundStatus.COMPLETED:
                # 重复提交/重复轮次必须与库内已保存轮次逐字段一致，不原地改写旧轮次。
                return existing
            if completed_requested:
                ended_at = _utc_now_text()
                if ended_at < existing.started_at:
                    ended_at = existing.started_at
                return ScanRound(
                    stage_task_id=self._stage_task_id,
                    scan_round=round_number,
                    status=ScanRoundStatus.COMPLETED,
                    started_at=existing.started_at,
                    ended_at=ended_at,
                )
            return ScanRound(
                stage_task_id=self._stage_task_id,
                scan_round=round_number,
                status=ScanRoundStatus.IN_PROGRESS,
                started_at=existing.started_at,
                ended_at=None,
            )
        started_at = self._round_started_at
        ended_at: str | None = None
        if completed_requested:
            ended_at = _utc_now_text()
            if ended_at < started_at:
                ended_at = started_at
        return ScanRound(
            stage_task_id=self._stage_task_id,
            scan_round=round_number,
            status=(
                ScanRoundStatus.COMPLETED
                if completed_requested
                else ScanRoundStatus.IN_PROGRESS
            ),
            started_at=started_at,
            ended_at=ended_at,
        )

    def _all_targets_complete_with(
        self,
        detail: Any,
        round_number: int,
        frequency: float,
        proposed_key: tuple[float, float] | None,
    ) -> bool:
        proposed_keys = self._detail_target_keys(detail, round_number)
        if proposed_key is not None:
            proposed_keys.add(proposed_key)
        return all(
            (frequency, target) in proposed_keys for target in self._grid_targets()
        )

    def _raw_points_for_frequency(
        self, detail: Any, frequency: float, round_number: int
    ) -> list[CommittedPoint]:
        return [
            point
            for point in detail.points
            if point.point.kind == POINT_KIND_DRIVER_RAW
            and point.point.scan_round == round_number
            and _same_number(point.point.frequency_ghz, frequency)
            and point.is_valid_measured_point
        ]

    def _raw_rows_for_frequency(
        self, frequency: float, round_number: int
    ) -> list[dict[str, float]]:
        detail = self._load_detail()
        rows: list[dict[str, float]] = []
        for point in self._raw_points_for_frequency(
            detail, frequency, round_number
        ):
            values = point.values
            source = _finite_number_value(
                values.get(VALUE_SOURCE_POWER_DBM), VALUE_SOURCE_POWER_DBM
            )
            output = _finite_number_value(
                values.get(VALUE_DRIVER_OUTPUT_POWER_DBM),
                VALUE_DRIVER_OUTPUT_POWER_DBM,
            )
            gain = _finite_number_value(values.get(VALUE_GAIN_DB), VALUE_GAIN_DB)
            rows.append(
                {
                    "source_power_dbm": source,
                    "driver_output_power_dbm": output,
                    "gain_db": gain,
                }
            )
        rows.sort(key=lambda row: row["source_power_dbm"])
        return rows

    def _build_formal_payload_from_detail(self, detail: Any) -> dict[str, Any]:
        """按每个频点最新完整非保护轮次的目标命中与 raw probe 重建正式映射。"""
        assert self._grid is not None
        try:
            selected = select_driver_mapping_formal_rounds(
                detail.rounds, detail.points, self._grid
            )
        except ResumeContractError as error:
            raise MeasurementError(
                f"驱动映射目标网格尚未完整覆盖，拒绝形成正式映射: {error}"
            ) from error
        completed = {
            frequency: item.scan_round for frequency, item in selected.items()
        }
        raw_points: dict[str, list[dict[str, float]]] = {}
        target_mapping: dict[str, list[dict[str, float]]] = {}
        tolerance = (
            DRIVER_MAPPING_HIT_TOLERANCE_DB + DRIVER_MAPPING_SOURCE_EPSILON_DB
        )
        for frequency in self._grid_frequencies():
            round_number = completed[frequency]
            if not driver_mapping_frequency_round_has_distinct_raw_support(
                detail.points,
                frequency_ghz=frequency,
                scan_round=round_number,
                target_inputs_dbm=self._grid_targets(),
            ):
                raise MeasurementError(
                    f"驱动映射 {frequency:g} GHz 目标命中重复使用原始探测，拒绝形成正式映射"
                )
            key = Frequency.from_ghz(frequency).key
            target_points = self._target_point_map(detail, round_number)
            raw_rows = self._raw_rows_for_frequency(frequency, round_number)
            if not raw_rows:
                raise MeasurementError(
                    f"驱动映射 {key} GHz 完成轮次缺少原始探测事实，拒绝形成正式映射"
                )
            raw_sources = [row["source_power_dbm"] for row in raw_rows]
            raw_min = min(raw_sources)
            raw_max = max(raw_sources)
            target_rows: list[dict[str, float]] = []
            for target in self._grid_targets():
                committed = target_points.get((frequency, target))
                if committed is None:
                    raise MeasurementError(
                        f"驱动映射 {key} GHz 目标 {target:g} dBm 缺少有效命中"
                    )
                values = committed.values
                source = _finite_number_value(
                    values.get(VALUE_SOURCE_POWER_DBM), VALUE_SOURCE_POWER_DBM
                )
                output = _finite_number_value(
                    values.get(VALUE_DRIVER_OUTPUT_POWER_DBM),
                    VALUE_DRIVER_OUTPUT_POWER_DBM,
                )
                if abs(output - target) > tolerance:
                    raise MeasurementError(
                        f"驱动映射 {key} GHz 目标 {target:g} dBm 命中超出容差"
                    )
                if source < raw_min - DRIVER_MAPPING_SOURCE_EPSILON_DB or source > raw_max + DRIVER_MAPPING_SOURCE_EPSILON_DB:
                    raise MeasurementError(
                        f"驱动映射 {key} GHz 目标 {target:g} dBm 命中源功率超出原始探测覆盖范围"
                    )
                if not any(
                    abs(row["source_power_dbm"] - source)
                    <= DRIVER_MAPPING_SOURCE_EPSILON_DB
                    and abs(row["driver_output_power_dbm"] - output)
                    <= DRIVER_MAPPING_HIT_TOLERANCE_DB
                    for row in raw_rows
                ):
                    raise MeasurementError(
                        f"驱动映射 {key} GHz 目标 {target:g} dBm 命中缺少同轮原始探测事实"
                    )
                target_rows.append(
                    {
                        "target_input_power_dbm": target,
                        "source_power_dbm": source,
                        "driver_output_power_dbm": output,
                    }
                )
            raw_points[key] = raw_rows
            target_mapping[key] = target_rows
        return {"raw_points": raw_points, "target_mapping": target_mapping}

    def _finalize_completed_storage(self, progress: ProgressSnapshot) -> None:
        """持久完成判据满足后把 MEASURING 迁移到 PENDING_PUBLISH。"""
        if self._resume_store is None or self._stage_task_id is None or self._grid is None:
            return
        detail = self._load_detail()
        summary = detail.summary
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            return
        if self._store_is_read_only(self._resume_store):
            raise MeasurementError("只读续测存档不允许执行交付状态写入")
        assessment = evaluate_measurement_completion(
            markers=progress.markers,
            grid=self._grid,
            progress=progress,
            rounds=detail.rounds,
            protection=summary.protection,
            points=detail.points,
        )
        if not assessment.measurement_complete:
            raise MeasurementError(
                "驱放映射持久完成判据未满足: "
                + ", ".join(assessment.reasons)
            )
        decision = self._resume_store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=self._stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=assessment.as_delivery_facts(),
            )
        )
        if not decision.allowed:
            raise ResumeStoreError(
                f"驱放映射完成后迁移 PENDING_PUBLISH 被拒绝: {decision.reason_code}",
                stage_task_id=self._stage_task_id,
                operation="transition_delivery_status",
            )

    def _finalize_after_commit_if_complete(self) -> None:
        if self._resume_store is None or self._stage_task_id is None or self._grid is None:
            return
        summary = self._resume_store.read_summary(self._stage_task_id)
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            return
        detail = self._load_detail()
        if not self._all_frequencies_complete(detail):
            return
        progress = self._read_progress()
        self._finalize_completed_storage(progress)

    def _try_finalize_completed_storage(self) -> None:
        if self._resume_store is None or self._stage_task_id is None or self._grid is None:
            return
        summary = self._resume_store.read_summary(self._stage_task_id)
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            return
        if self._store_is_read_only(self._resume_store):
            return
        if not self._all_frequencies_complete(self._load_detail()):
            return
        progress = self._read_progress()
        self._finalize_completed_storage(progress)

    def _plan_resume(self) -> _DriverMappingPlan:
        assert self._resume_store is not None and self._stage_task_id is not None and self._grid is not None
        summary = self._resume_store.read_summary(self._stage_task_id)
        if summary.protection is not None and summary.protection.blocks_resume:
            raise MeasurementError("功率保护尚未由操作者排除，禁止直接续测驱放映射任务")
        detail = self._load_detail()
        progress = summary.progress
        all_complete = self._all_frequencies_complete(detail)
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            if (
                summary.delivery_status is TaskDeliveryStatus.PENDING_PUBLISH
                and all_complete
            ):
                return _DriverMappingPlan(
                    "complete_existing"
                )
            raise MeasurementError(
                f"存档交付状态为 {summary.delivery_status.value}，不允许直接续测写入"
            )
        read_only = self._store_is_read_only(self._resume_store)
        if all_complete:
            if read_only:
                return _DriverMappingPlan(
                    "complete_existing"
                )
            return _DriverMappingPlan(
                "finalize_existing"
            )
        if read_only:
            raise MeasurementError("只读续测存档不允许启动续测写入")

        completed = self._completed_frequency_rounds(detail)
        incomplete_freqs = [
            frequency
            for frequency in self._grid_frequencies()
            if frequency not in completed
        ]
        # 新轮必须晚于库内所有已持久化的轮次与点事实，旧档缺失轮次登记时也不能复用
        # 旧点所在轮号或回填缺失状态；全新任务尚无任何轮次/点时仍从第 1 轮开始。
        observed_rounds = [item.scan_round for item in detail.rounds]
        observed_rounds.extend(point.point.scan_round for point in detail.points)
        if progress.scan_round > 1:
            observed_rounds.append(progress.scan_round)
        next_round = max(observed_rounds, default=0) + 1
        if next_round + len(incomplete_freqs) - 1 > 2**63 - 1:
            raise MeasurementError("续测扫描轮次已达到可持久化上限，拒绝启动硬件动作")
        frequency_rounds = tuple(
            (Frequency.from_ghz(frequency), next_round + index)
            for index, frequency in enumerate(incomplete_freqs)
        )
        return _DriverMappingPlan(
            "run",
            frequency_rounds,
        )

    def _run_resumable(self) -> dict[str, Any]:
        try:
            plan = self._plan_resume()
            self._check_cancelled()
            if plan.mode == "complete_existing":
                return self._build_formal_payload_from_detail(self._load_detail())
            if plan.mode == "finalize_existing":
                self._try_finalize_completed_storage()
                return self._build_formal_payload_from_detail(self._load_detail())
            self.inst_ctrl.setup_driver_amplifier_power()
            self.inst_ctrl.power_on_driver()
            for frequency, round_number in plan.frequency_rounds:
                self._check_cancelled()
                self._round_started_at = _utc_now_text()
                self._measure_frequency_resumable(
                    frequency, round_number=round_number
                )
            self._check_cancelled()
            payload = self._build_formal_payload_from_detail(self._load_detail())
            self._save(payload)
            return payload
        except ResumeStoreError as error:
            failure = (
                None
                if self.checkpoint is None
                else getattr(self.checkpoint, "last_storage_failure", None)
            )
            if (
                failure is not None
                and getattr(failure, "error", None) is error
                and getattr(
                    self.checkpoint, "last_storage_failure_alarm_published", False
                )
            ):
                self._request_safety_shutdown_safely(error)
            else:
                self._report_storage_failure(error)
            raise
        finally:
            self._finish_run_cleanup()

    def _commit_checkpoint_point(
        self,
        point: CommittedPoint,
        *,
        round_number: int,
        proposed_target_key: tuple[float, float] | None,
        realtime_data: Mapping[str, Any] | None,
        publish_realtime: bool,
        publish_progress: bool,
    ) -> Any | None:
        try:
            assert self._resume_store is not None and self._stage_task_id is not None
            if self.checkpoint is None:
                raise MeasurementError("当前驱动映射服务没有可写入的逐点提交适配器（只读存档）")
            summary = self._resume_store.read_summary(self._stage_task_id)
            if summary.protection is not None and summary.protection.blocks_resume:
                raise MeasurementError("功率保护尚未由操作者排除，禁止提交驱放映射测量点")
            if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
                if (
                    summary.delivery_status is TaskDeliveryStatus.PENDING_PUBLISH
                    and self._all_frequencies_complete(self._load_detail())
                ):
                    return None
                raise MeasurementError("存档已离开 MEASURING 状态，拒绝继续提交驱放映射测量点")
            detail = self._load_detail()
            target_keys = self._detail_target_keys(detail, round_number)
            if proposed_target_key is not None:
                target_keys.add(proposed_target_key)
            markers = self._build_markers_from_target_keys(target_keys, round_number)
            closes_round = False
            if proposed_target_key is not None:
                closes_round = self._all_targets_complete_with(
                    detail,
                    round_number,
                    proposed_target_key[0],
                    proposed_target_key,
                )
            scan_round = self._build_scan_round(
                round_number, closes_round, detail=detail
            )
            result = self._commit_checkpoint(
                point,
                markers=markers,
                scan_round=scan_round,
                realtime_data=realtime_data,
                progress_stage="scan",
                measurement=self.measurement_type,
                publish_realtime=publish_realtime,
                publish_progress=publish_progress,
            )
        except ResumeStoreError as error:
            failure = (
                None
                if self.checkpoint is None
                else getattr(self.checkpoint, "last_storage_failure", None)
            )
            if (
                failure is None
                or getattr(failure, "error", None) is not error
                or not getattr(
                    self.checkpoint, "last_storage_failure_alarm_published", False
                )
            ):
                self._report_storage_failure(error)
            else:
                self._request_safety_shutdown_safely(error)
            raise
        if result is not None and point.point.kind == POINT_KIND_TARGET:
            try:
                self._finalize_after_commit_if_complete()
            except ResumeStoreError as error:
                self._report_storage_failure(error)
                raise
        return result

    def _report_storage_failure(self, error: ResumeStoreError) -> None:
        from application.dto.measurement_events import MessageEvent

        if any(reported is error for reported in self._reported_storage_errors):
            return
        self._reported_storage_errors.append(error)
        position = (
            None
            if self.checkpoint is None
            else getattr(self.checkpoint, "last_success_position", None)
        )
        position_text = (
            "none"
            if position is None
            else (
                f"round {getattr(position, 'scan_round', '?')}, "
                f"point {getattr(position, 'point', '?')}"
            )
        )
        callback_errors: list[BaseException] = []
        PointCommitAdapter._attempt_safely(
            callback_errors, lambda: self.request_safety_shutdown()
        )
        if self.event_sink is not None:
            PointCommitAdapter._attempt_safely(
                callback_errors,
                lambda: self.event_sink.publish(
                    MessageEvent(
                        self.run_id,
                        message=(
                            f"Resume storage failed: {error}; "
                            f"last committed position: {position_text}"
                        ),
                        level="error",
                    )
                ),
            )
        for callback_error in callback_errors:
            error.add_note(
                "续测存档失败通知回调异常 "
                f"({type(callback_error).__name__}): {callback_error}"
            )

    def _request_safety_shutdown_safely(self, error: ResumeStoreError) -> None:
        callback_errors: list[BaseException] = []
        PointCommitAdapter._attempt_safely(
            callback_errors, lambda: self.request_safety_shutdown()
        )
        for callback_error in callback_errors:
            error.add_note(
                "续测存档停止回调异常 "
                f"({type(callback_error).__name__}): {callback_error}"
            )

    def commit_raw_probe(
        self,
        frequency: float,
        source_power_dbm: float,
        driver_output_power_dbm: float,
        analyzer_raw_dbm: float,
        *,
        scan_round: int | None = None,
        publish_realtime: bool = True,
    ) -> Any | None:
        """立即提交一条有效探测读数（driver_raw_point），不增加目标进度。"""
        self._require_resume_ready()
        assert self._stage_task_id is not None
        frequency_value = self._normalize_frequency(frequency)
        source = _finite_number_value(source_power_dbm, "source_power_dbm")
        output = _finite_number_value(
            driver_output_power_dbm, "driver_output_power_dbm"
        )
        analyzer_raw = _finite_number_value(analyzer_raw_dbm, "analyzer_raw_dbm")
        round_number = (
            self._read_progress().scan_round
            if scan_round is None
            else _normalize_scan_round(scan_round)
        )
        point = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=self._stage_task_id,
                measurement_type=self.measurement_type,
                scan_round=round_number,
                frequency_ghz=frequency_value,
                kind=POINT_KIND_DRIVER_RAW,
                source_power_dbm=source,
            ),
            values={
                VALUE_SOURCE_POWER_DBM: source,
                VALUE_DRIVER_OUTPUT_POWER_DBM: output,
                VALUE_GAIN_DB: output - source,
                VALUE_ANALYZER_RAW_DBM: analyzer_raw,
            },
            valid=True,
            complete=True,
        )
        realtime_data = {
            "frequency": frequency_value,
            "source_power_dbm": source,
            "driver_output_power_dbm": output,
            "gain_db": output - source,
            "analyzer_raw_power_dbm": analyzer_raw,
        }
        return self._commit_checkpoint_point(
            point,
            round_number=round_number,
            proposed_target_key=None,
            realtime_data=realtime_data if publish_realtime else None,
            publish_realtime=publish_realtime,
            publish_progress=False,
        )

    def commit_target_hit(
        self,
        frequency: float,
        target_input_dbm: float,
        source_power_dbm: float,
        driver_output_power_dbm: float,
        *,
        scan_round: int | None = None,
        publish_realtime: bool = True,
        publish_progress: bool = True,
    ) -> Any | None:
        """确认命中位于既有实测容差内后提交独立 driver_target_point（计入目标进度）。"""
        self._require_resume_ready()
        assert self._stage_task_id is not None
        frequency_value = self._normalize_frequency(frequency)
        target = self._normalize_target(target_input_dbm)
        source = _finite_number_value(source_power_dbm, "source_power_dbm")
        output = _finite_number_value(
            driver_output_power_dbm, "driver_output_power_dbm"
        )
        tolerance = (
            DRIVER_MAPPING_HIT_TOLERANCE_DB + DRIVER_MAPPING_SOURCE_EPSILON_DB
        )
        if abs(output - target) > tolerance:
            raise MeasurementError(
                f"驱动映射 {frequency_value:g} GHz 目标 {target:g} dBm 命中 "
                f"输出 {output:g} dBm 超出 ±{DRIVER_MAPPING_HIT_TOLERANCE_DB:g} dB 容差"
            )
        round_number = (
            self._read_progress().scan_round
            if scan_round is None
            else _normalize_scan_round(scan_round)
        )
        point = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=self._stage_task_id,
                measurement_type=self.measurement_type,
                scan_round=round_number,
                frequency_ghz=frequency_value,
                target_input_dbm=target,
                kind=POINT_KIND_TARGET,
            ),
            values={
                VALUE_TARGET_INPUT_POWER_DBM: target,
                VALUE_SOURCE_POWER_DBM: source,
                VALUE_DRIVER_OUTPUT_POWER_DBM: output,
                VALUE_GAIN_DB: output - source,
            },
            valid=True,
            complete=True,
        )
        realtime_data = {
            "frequency": frequency_value,
            "target_input_power_dbm": target,
            "source_power_dbm": source,
            "driver_output_power_dbm": output,
            "gain_db": output - source,
        }
        return self._commit_checkpoint_point(
            point,
            round_number=round_number,
            proposed_target_key=(frequency_value, target),
            realtime_data=realtime_data if publish_realtime else None,
            publish_realtime=publish_realtime,
            publish_progress=publish_progress,
        )

    def _commit_raw_probe_resumable(
        self,
        frequency: Frequency,
        probe: DriverMappingProbe,
        *,
        round_number: int,
        realtime_data: Mapping[str, Any] | None,
    ) -> Any | None:
        assert self._stage_task_id is not None
        return self._commit_checkpoint_point(
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=self._stage_task_id,
                    measurement_type=self.measurement_type,
                    scan_round=round_number,
                    frequency_ghz=frequency.ghz,
                    kind=POINT_KIND_DRIVER_RAW,
                    source_power_dbm=probe.source_power.dbm,
                ),
                values={
                    VALUE_SOURCE_POWER_DBM: probe.source_power.dbm,
                    VALUE_DRIVER_OUTPUT_POWER_DBM: probe.output_power.dbm,
                    VALUE_GAIN_DB: probe.output_power.dbm - probe.source_power.dbm,
                    VALUE_ANALYZER_RAW_DBM: probe.raw_power.dbm,
                },
                valid=True,
                complete=True,
            ),
            round_number=round_number,
            proposed_target_key=None,
            realtime_data=realtime_data,
            publish_realtime=True,
            publish_progress=False,
        )

    def _commit_target_hit_resumable(
        self,
        frequency: Frequency,
        target_dbm: float,
        hit: DriverMappingProbe,
        *,
        round_number: int,
    ) -> Any | None:
        assert self._stage_task_id is not None
        return self.commit_target_hit(
            frequency.ghz,
            target_dbm,
            hit.source_power.dbm,
            hit.output_power.dbm,
            scan_round=round_number,
            publish_realtime=True,
            publish_progress=True,
        )

    # -- 单频点扫描 --------------------------------------------------------

    def _measure_frequency(
        self,
        frequency: Frequency,
        *,
        frequency_index: int,
        frequency_count: int,
    ) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
        """扫描一个频点，返回（原始实测点, 目标表）。

        目标表与原始点来自同一次扫描：每个目标命中后立即把该命中点写成一行
        ``target_input_power_dbm / source_power_dbm / driver_output_power_dbm``。
        命中容差意味着实测输出不一定精确等于目标值，因此不能靠“从原始曲线反插值”
        生成目标表（曲线端点可能覆盖不到目标），直接采用实际命中点既保证覆盖全部
        目标，也保证源功率一定落在已实测范围内。
        """
        probes: list[DriverMappingProbe] = []
        target_rows: list[dict[str, float]] = []
        # 初始占位功率同样不能越过驱放上限；RF 尚未打开，但保持所有下发值一致。
        self.inst_ctrl.set_power(min(-40.0, self.source_power_max_dbm))
        self.inst_ctrl.set_frequency(frequency.ghz)
        self.inst_ctrl.set_center_frequency(frequency.ghz)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        self.inst_ctrl.rf_output_on()
        try:
            self._measure_probe(
                frequency,
                self._initial_source_power(),
                probes,
                target_dbm=self.target_powers[0].dbm,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                completed_targets=0,
            )
            for target_index, target in enumerate(self.target_powers):
                self._check_cancelled()
                hit = find_unused_hit(probes, target.dbm)
                if hit is None:
                    hit = self._search_target(
                        frequency,
                        target.dbm,
                        probes,
                        frequency_index=frequency_index,
                        frequency_count=frequency_count,
                        completed_targets=target_index,
                    )
                # 分配命中是状态转移：读数返回后到达的停止请求不得让最后一个目标
                # 以“已完成”的身份进入结果。
                self._check_cancelled()
                hit.used = True
                target_rows.append(
                    {
                        "target_input_power_dbm": target.dbm,
                        "source_power_dbm": hit.source_power.dbm,
                        "driver_output_power_dbm": hit.output_power.dbm,
                    }
                )
                self._progress(
                    (
                        frequency_index
                        + (target_index + 1) / len(self.target_powers)
                    )
                    / frequency_count,
                    "scan",
                )
            return [
                {
                    "source_power_dbm": probe.source_power.dbm,
                    "driver_output_power_dbm": probe.output_power.dbm,
                    "gain_db": probe.output_power.dbm - probe.source_power.dbm,
                }
                for probe in probes
            ], target_rows
        finally:
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                defer_successful_cancellation=True,
            )

    def _initial_source_power(self) -> float:
        """最低目标输入 - 预估增益 - 安全余量，并收敛到硬件可设范围。"""
        value = (
            self.target_powers[0].dbm
            - self.gain_estimate.db
            - DRIVER_MAPPING_SAFETY_MARGIN_DB
        )
        return min(
            max(value, DRIVER_MAPPING_SOURCE_MIN_DBM),
            self.source_power_max_dbm,
        )

    # -- S2.3 续测模式单频点扫描 -------------------------------------------

    def _measure_frequency_resumable(
        self, frequency: Frequency, *, round_number: int
    ) -> None:
        """在指定扫描轮次内扫描一个频点，每次有效探测/目标命中立即提交。"""
        probes: list[DriverMappingProbe] = []
        self.inst_ctrl.set_power(min(-40.0, self.source_power_max_dbm))
        self.inst_ctrl.set_frequency(frequency.ghz)
        self.inst_ctrl.set_center_frequency(frequency.ghz)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        self.inst_ctrl.rf_output_on()
        try:
            self._measure_probe_resumable(
                frequency,
                self._initial_source_power(),
                probes,
                target_dbm=self.target_powers[0].dbm,
                round_number=round_number,
            )
            for target in self.target_powers:
                self._check_cancelled()
                hit = find_unused_hit(probes, target.dbm)
                if hit is None:
                    hit = self._search_target_resumable(
                        frequency,
                        target.dbm,
                        probes,
                        round_number=round_number,
                    )
                self._check_cancelled()
                hit.used = True
                self._commit_target_hit_resumable(
                    frequency,
                    target.dbm,
                    hit,
                    round_number=round_number,
                )
        finally:
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                defer_successful_cancellation=True,
            )

    def _measure_probe_resumable(
        self,
        frequency: Frequency,
        source_power: float,
        probes: list[DriverMappingProbe],
        *,
        target_dbm: float,
        round_number: int,
    ) -> DriverMappingProbe:
        self._check_cancelled()
        source = PowerDbm(source_power)
        self.inst_ctrl.set_power(source.dbm)
        self._wait_or_cancel(self.settle_delay_s)
        raw = self.inst_ctrl.measure_power_with_average()
        output = compensate_driver_output_power(
            PowerDbm(raw),
            frequency,
            self.loss_table,
            self.attenuator_value,
        )
        probe = DriverMappingProbe(source, PowerDbm(raw), output)
        gain = output.dbm - source.dbm
        probe_index = len(probes) + 1
        # 读数已经产生，但停止请求在测量期间到达时不得提交该点。
        self._check_cancelled()
        logger.info(
            "驱动映射探测 run_id=%s frequency_ghz=%.6g target_dbm=%.6f "
            "probe_index=%d source_set_dbm=%.6f analyzer_raw_dbm=%.6f "
            "driver_output_dbm=%.6f gain_db=%.6f round=%d",
            self.run_id,
            frequency.ghz,
            target_dbm,
            probe_index,
            source.dbm,
            raw,
            output.dbm,
            gain,
            round_number,
        )
        sweep_data = {
            "input_power_sg": [
                point.source_power.dbm for point in probes
            ]
            + [source.dbm],
            "output_power_driver": [
                point.output_power.dbm for point in probes
            ]
            + [output.dbm],
            "gain": [
                point.output_power.dbm - point.source_power.dbm
                for point in probes
            ]
            + [gain],
        }
        realtime_data = {
            "frequency": frequency.ghz,
            "target_dbm": target_dbm,
            "probe_index": probe_index,
            "analyzer_raw_power_dbm": raw,
            "gain_db": gain,
            "sweep_data": sweep_data,
            "current_point": {
                "input_power": source.dbm,
                "output_power": output.dbm,
            },
        }
        # 逐点提交由适配器在成功提交后发布实时事件；失败不留成功事件。
        self._commit_raw_probe_resumable(
            frequency,
            probe,
            round_number=round_number,
            realtime_data=realtime_data,
        )
        probes.append(probe)
        self._check_cancelled()
        return probe

    def _search_target_resumable(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[DriverMappingProbe],
        *,
        round_number: int,
    ) -> DriverMappingProbe:
        def measure(source_power: float) -> DriverMappingProbe:
            return self._measure_probe_resumable(
                frequency,
                source_power,
                probes,
                target_dbm=target_dbm,
                round_number=round_number,
            )

        try:
            return search_target(
                probes,
                target_dbm,
                source_power_max_dbm=self.source_power_max_dbm,
                gain_estimate_db=self.gain_estimate.db,
                max_attempts=DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET,
                measure=measure,
                on_source_selected=lambda decision: self._log_search_decision(
                    frequency, target_dbm, probes, decision
                ),
            )
        except DriverMappingSearchExhausted as exhausted:
            self._raise_search_failure(frequency, target_dbm, probes, exhausted)

    def _measure_probe(
        self,
        frequency: Frequency,
        source_power: float,
        probes: list[DriverMappingProbe],
        *,
        target_dbm: float,
        frequency_index: int,
        frequency_count: int,
        completed_targets: int,
    ) -> DriverMappingProbe:
        self._check_cancelled()
        source = PowerDbm(source_power)
        self.inst_ctrl.set_power(source.dbm)
        self._wait_or_cancel(self.settle_delay_s)
        raw = self.inst_ctrl.measure_power_with_average()
        output = compensate_driver_output_power(
            PowerDbm(raw),
            frequency,
            self.loss_table,
            self.attenuator_value,
        )
        probe = DriverMappingProbe(source, PowerDbm(raw), output)
        probes.append(probe)
        gain = output.dbm - source.dbm
        logger.info(
            "驱动映射探测 run_id=%s frequency_ghz=%.6g target_dbm=%.6f "
            "probe_index=%d source_set_dbm=%.6f analyzer_raw_dbm=%.6f "
            "driver_output_dbm=%.6f gain_db=%.6f",
            self.run_id,
            frequency.ghz,
            target_dbm,
            len(probes),
            source.dbm,
            raw,
            output.dbm,
            gain,
        )
        sweep_data = {
            "input_power_sg": [point.source_power.dbm for point in probes],
            "output_power_driver": [point.output_power.dbm for point in probes],
            "gain": [
                point.output_power.dbm - point.source_power.dbm for point in probes
            ],
        }
        _publish(
            self.event_sink,
            RealtimeDataEvent(
                self.run_id,
                measurement=self.measurement_type,
                data={
                    "frequency": frequency.ghz,
                    "target_dbm": target_dbm,
                    "probe_index": len(probes),
                    "analyzer_raw_power_dbm": raw,
                    "gain_db": gain,
                    "sweep_data": sweep_data,
                    "current_point": {
                        "input_power": source.dbm,
                        "output_power": output.dbm,
                    },
                },
            ),
        )
        self._progress(
            (
                frequency_index
                + completed_targets / len(self.target_powers)
            )
            / frequency_count,
            "scan",
        )
        # 读数已经产生，但停止请求在测量期间到达时必须在这里生效：命中判定与
        # 后续目标都不得越过取消边界，当前频点也不会被计入完整结果。
        self._check_cancelled()
        return probe

    def _search_target(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[DriverMappingProbe],
        *,
        frequency_index: int,
        frequency_count: int,
        completed_targets: int,
    ) -> DriverMappingProbe:
        """通过测量回调执行纯搜索；失败现场由服务记录并上报。"""

        def measure(source_power: float) -> DriverMappingProbe:
            return self._measure_probe(
                frequency,
                source_power,
                probes,
                target_dbm=target_dbm,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                completed_targets=completed_targets,
            )

        try:
            return search_target(
                probes,
                target_dbm,
                source_power_max_dbm=self.source_power_max_dbm,
                gain_estimate_db=self.gain_estimate.db,
                max_attempts=DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET,
                measure=measure,
                on_source_selected=lambda decision: self._log_search_decision(
                    frequency, target_dbm, probes, decision
                ),
            )
        except DriverMappingSearchExhausted as exhausted:
            self._raise_search_failure(frequency, target_dbm, probes, exhausted)

    def _raise_search_failure(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[DriverMappingProbe],
        exhausted: DriverMappingSearchExhausted,
    ) -> None:
        """把搜索终态翻译成服务错误，并保留诊断快照与日志事实。"""
        if exhausted.kind == "attempt_limit":
            if exhausted.bracket_source_dbm is not None:
                lower_source, upper_source = exhausted.bracket_source_dbm
                interval = (
                    f"目标已被源功率 [{lower_source}, {upper_source}] dBm 包围"
                )
            else:
                interval = "目标仍未被实测输出包围"
            reason = (
                f"驱动映射 {frequency.key} GHz 在 "
                f"{DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET} 次测量内未为 "
                f"{target_dbm} dBm 目标找到 ±{DRIVER_MAPPING_HIT_TOLERANCE_DB} dB "
                f"命中点（{interval}）"
            )
            self._diagnostic_failure = self._build_diagnostic_failure(
                frequency, target_dbm, probes, [], reason
            )
            logger.error(
                "驱动映射搜索达到测量上限 run_id=%s frequency_ghz=%.6g "
                "target_dbm=%.6f probe_count=%d error=%s",
                self.run_id,
                frequency.ghz,
                target_dbm,
                len(probes),
                reason,
            )
            raise DriverMappingError(reason) from None
        candidates = list(exhausted.candidates)
        reason = self._no_progress_reason(frequency, target_dbm, candidates)
        self._diagnostic_failure = self._build_diagnostic_failure(
            frequency, target_dbm, probes, candidates, reason
        )
        logger.error(
            "驱动映射搜索无进展 run_id=%s frequency_ghz=%.6g target_dbm=%.6f "
            "candidates_dbm=%s probe_count=%d error=%s",
            self.run_id,
            frequency.ghz,
            target_dbm,
            candidates,
            len(probes),
            reason,
        )
        raise DriverMappingError(reason) from None

    def _log_search_decision(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[DriverMappingProbe],
        decision: SourceSearchDecision,
    ) -> None:
        """记录候选全部测过后的回退事实；搜索模块自身不写日志。"""
        bracket_source = decision.bracket_source_dbm
        if decision.fallback == "bracket_gap" and bracket_source is not None:
            lower_source, upper_source = bracket_source
            logger.warning(
                "驱动映射搜索候选点已测过，回退到未测区间 run_id=%s "
                "frequency_ghz=%.6g target_dbm=%.6f fallback_source_dbm=%.6f "
                "bracket_source_dbm=[%.6f, %.6f] probe_count=%d",
                self.run_id,
                frequency.ghz,
                target_dbm,
                decision.source_power,
                lower_source,
                upper_source,
                len(probes),
            )
        elif decision.fallback == "frontier":
            logger.warning(
                "驱动映射搜索候选点已测过，沿目标方向推进 run_id=%s "
                "frequency_ghz=%.6g target_dbm=%.6f fallback_source_dbm=%.6f "
                "probe_count=%d",
                self.run_id,
                frequency.ghz,
                target_dbm,
                decision.source_power,
                len(probes),
            )

    def _build_diagnostic_failure(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[DriverMappingProbe],
        candidates: list[float],
        reason: str,
    ) -> dict[str, Any]:
        """把当前服务的失败现场交给诊断模块构造纯快照。"""
        return build_failure_snapshot(
            DriverMappingDiagnosticContext(
                measurement_type=self.measurement_type,
                run_id=self.run_id,
                frequency_ghz=frequency.ghz,
                target_dbm=target_dbm,
                source_power_min_dbm=DRIVER_MAPPING_SOURCE_MIN_DBM,
                source_power_max_dbm=self.source_power_max_dbm,
                driver_gain_estimate_db=self.gain_estimate.db,
                attenuator_db=self.attenuator_value.db,
            ),
            probes=probes,
            candidates=candidates,
            reason=reason,
        )

    def _no_progress_reason(
        self, frequency: Frequency, target_dbm: float, candidates: list[float]
    ) -> str:
        """区分“源功率到界”和一般无进展，两种失败都必须可诊断。"""
        boundary: str | None = None
        for candidate in candidates:
            if candidate <= (
                DRIVER_MAPPING_SOURCE_MIN_DBM + DRIVER_MAPPING_SOURCE_EPSILON_DB
            ):
                boundary = f"下界 {DRIVER_MAPPING_SOURCE_MIN_DBM:g} dBm"
                break
            if candidate >= (
                self.source_power_max_dbm - DRIVER_MAPPING_SOURCE_EPSILON_DB
            ):
                boundary = f"上界 {self.source_power_max_dbm:g} dBm"
                if self.source_power_max_dbm < DRIVER_MAPPING_SOURCE_MAX_DBM:
                    boundary += "（受驱放最大输入功率限制）"
                break
        if boundary is not None:
            return (
                f"驱动映射 {frequency.key} GHz 的 {target_dbm} dBm 目标在源功率"
                f"{boundary} 已无有效进展：目标超出可设源功率范围，"
                "未生成完整映射"
            )
        return (
            f"驱动映射 {frequency.key} GHz 无法在源功率 "
            f"[{DRIVER_MAPPING_SOURCE_MIN_DBM}, {self.source_power_max_dbm}] dBm "
            f"内为 {target_dbm} dBm 目标找到新的可测点（无有效进展）"
        )


__all__ = [
    "DriverMappingError",
    "DriverPowerMappingService",
]
