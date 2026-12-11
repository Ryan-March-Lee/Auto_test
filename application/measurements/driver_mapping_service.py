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
from typing import Any, Mapping

from application.dto.measurement_events import RealtimeDataEvent
from application.errors import MeasurementError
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
from application.ports.measurement_instrument import (
    DRIVER_POWER_CAPABILITIES,
    SIGNAL_MEASUREMENT_CAPABILITIES,
    MeasurementInstrumentPort,
)


logger = logging.getLogger("pa_auto_test." + __name__)

# 驱动映射扫描的收敛与安全边界。
#
# 起点公式：最低目标输入 - 驱动功放预估增益 - 安全余量。扫描在
# 该起点向上自适应推进；源功率无论起点推算结果如何都不得越过硬件可设范围。
DRIVER_MAPPING_SAFETY_MARGIN_DB = 10.0
DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET = 32


class DriverMappingError(MeasurementError):
    """驱动映射扫描无法在源功率范围内为某个目标取得实测命中点。"""



def _config_number(config: Mapping[str, Any], key: str, label: str) -> float:
    """读取驱动映射必需的有限数值配置；缺失/非数值在硬件动作前失败。"""
    value = config.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"驱动映射配置缺少有效的{label}: {key}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"驱动映射配置的{label}必须是有限数值: {key}={value!r}")
    return number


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
                 loss_data: Mapping[str, Any], **kwargs: Any):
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
        作为正式输入，避免把“部分频点”伪装成可执行的目标网格。
        """
        return {
            "raw_points": {
                key: [dict(point) for point in points]
                for key, points in self._mapping.items()
            }
        }

    def diagnostic_failure_payload(self) -> dict[str, Any] | None:
        """返回最近一次驱动映射搜索失败的现场快照（调用方可安全修改的副本）。"""
        if self._diagnostic_failure is None:
            return None
        return copy_failure_snapshot(self._diagnostic_failure)

    @classmethod
    def required_capabilities(cls, config: Mapping[str, Any]) -> tuple[str, ...]:
        return SIGNAL_MEASUREMENT_CAPABILITIES + DRIVER_POWER_CAPABILITIES

    def run(self) -> dict[str, Any]:
        mapping = self._mapping
        # 诊断快照只属于本次执行的搜索失败；复用服务重新运行或在下一次执行的构造
        # 阶段失败时，不能把上一轮的探测现场当成当前失败保存。
        self._diagnostic_failure = None
        # 目标表只登记完整扫完的频点；键是目标 DUT 输入功率，不是源功率。
        target_mapping: dict[str, list[dict[str, float]]] = {}
        try:
            # 停止请求优先于任何设备动作：已经取消的运行不再给驱放上电。
            self._check_cancelled()
            self.inst_ctrl.setup_driver_amplifier_power()
            self.inst_ctrl.power_on_driver()
            frequencies = tuple(
                Frequency.from_ghz(value) for value in self.config["test_frequencies"]
            )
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
            finish_cleanup_with_events(
                lambda: self._cleanup(power_cleanup=self.inst_ctrl.power_off_driver),
                events=self.cleanup_events,
                run_id=self.run_id,
                stage="driver_mapping",
                operation_id=self.cleanup_operation_id,
                reason="driver_mapping_cleanup",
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
