"""驱动映射搜索的纯决策逻辑。

本模块只回答“下一个源功率测哪里”和“哪条实测读数可以独立满足目标”：输入是已经
测得的探测轨迹与目标输出，输出是候选源功率或明确的搜索终态。它不打开仪器、不
发布事件、不写诊断快照，也不记录日志——硬件动作、取消检查点和失败现场仍由
:class:`application.measurements.driver_mapping_service.DriverPowerMappingService` 负责。

保持不变的搜索语义：

- 已形成目标输出两侧的 bracket 时，先尝试中点与两个四分点，再回退到 bracket 内
  最大的未测源功率间隔；
- 未形成 bracket 时按“实测输出误差 / 局部斜率”推进，步长受上下限约束，候选重复
  时沿目标方向推进一个最大步长；
- 同一个实测读数只能分配给一个目标，命中容差包含浮点 epsilon；
- 源功率始终收敛在信号源硬件可设范围内；任何在界内的重复候选都不算有效进展。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from application.measurements.amplifier_scan_plan import (
    SIGNAL_SOURCE_POWER_EPSILON_DB,
    SIGNAL_SOURCE_POWER_MAX_DBM,
    SIGNAL_SOURCE_POWER_MIN_DBM,
)
from domain.measurement.values import PowerDbm

__all__ = [
    "DRIVER_MAPPING_HIT_TOLERANCE_DB",
    "DRIVER_MAPPING_MAX_STEP_DB",
    "DRIVER_MAPPING_MIN_SLOPE",
    "DRIVER_MAPPING_MIN_STEP_DB",
    "DRIVER_MAPPING_SOURCE_EPSILON_DB",
    "DRIVER_MAPPING_SOURCE_MAX_DBM",
    "DRIVER_MAPPING_SOURCE_MIN_DBM",
    "DriverMappingProbe",
    "DriverMappingSearchExhausted",
    "SIGNAL_SOURCE_POWER_EPSILON_DB",
    "SIGNAL_SOURCE_POWER_MAX_DBM",
    "SIGNAL_SOURCE_POWER_MIN_DBM",
    "SourceSearchDecision",
    "bracket",
    "find_unused_hit",
    "is_measured",
    "next_source",
    "search_target",
    "slope_hint",
    "widest_unmeasured_bracket_gap",
]

# 信号源可设定的功率范围（dBm）由扫描计划模块唯一定义：驱动映射用它约束搜索
# 候选，主功放无驱动模式在打开 RF 之前用同一范围预检“目标 DUT 输入 + 线①”反算出
# 的源功率，两处共用一份。
DRIVER_MAPPING_SOURCE_MIN_DBM = SIGNAL_SOURCE_POWER_MIN_DBM
DRIVER_MAPPING_SOURCE_MAX_DBM = SIGNAL_SOURCE_POWER_MAX_DBM
DRIVER_MAPPING_SOURCE_EPSILON_DB = SIGNAL_SOURCE_POWER_EPSILON_DB

# 命中容差与推进步长/斜率的收敛边界。
DRIVER_MAPPING_HIT_TOLERANCE_DB = 0.2
DRIVER_MAPPING_MIN_STEP_DB = 0.05
DRIVER_MAPPING_MAX_STEP_DB = 10.0
DRIVER_MAPPING_MIN_SLOPE = 0.05


@dataclass
class DriverMappingProbe:
    """单个频点的一次实测：源功率、补偿后驱放输出与是否已分配给目标。

    原始点必须保留每一次测量，命中读数只标记 ``used``，不从曲线中删除；同一读数
    不能再次满足另一个目标。
    """

    source_power: PowerDbm
    raw_power: PowerDbm
    output_power: PowerDbm
    used: bool = False


@dataclass(frozen=True)
class SourceSearchDecision:
    """一次源功率决策：候选集合与最终选中的、尚未测量的源功率。

    ``fallback`` 只描述候选点都测过之后的回退路径（``"bracket_gap"`` /
    ``"frontier"``），供服务适配层记录告警；``bracket_source_dbm`` 是回退到最大
    未测间隔时的 bracket 源功率边界（已排序），用于同一条告警。
    """

    source_power: float
    candidates: tuple[float, ...]
    fallback: str | None = None
    bracket_source_dbm: tuple[float, float] | None = None


class DriverMappingSearchExhausted(Exception):
    """搜索在源功率范围内无法继续推进。

    ``kind`` 区分两种终态：``"no_progress"`` 表示界内已没有新的候选点，
    ``"attempt_limit"`` 表示目标在单目标测量上限内仍未命中。``candidates`` 保留
    无进展时尝试过的候选（诊断快照使用）；``bracket_source_dbm`` 保留测量上限
    触发时的 bracket 源功率边界（错误说明使用），未形成 bracket 时为 ``None``。
    """

    def __init__(
        self,
        *,
        kind: str,
        candidates: tuple[float, ...] = (),
        bracket_source_dbm: tuple[float, float] | None = None,
    ) -> None:
        self.kind = kind
        self.candidates = candidates
        self.bracket_source_dbm = bracket_source_dbm
        super().__init__(kind)


def bracket(
    probes: list[DriverMappingProbe], target_dbm: float
) -> tuple[DriverMappingProbe | None, DriverMappingProbe | None]:
    """返回目标输出两侧最近的实测点：输出低于目标的下点与高于目标的上点。

    输出完全相等时不算 bracket（命中判定由 :func:`find_unused_hit` 负责）；同一
    输出值出现多次时取源功率更接近目标方向的一侧，保证 bracket 只由实测读数构成。
    """
    lower: DriverMappingProbe | None = None
    upper: DriverMappingProbe | None = None
    for probe in probes:
        if probe.output_power.dbm < target_dbm:
            if (
                lower is None
                or probe.output_power.dbm > lower.output_power.dbm
                or (
                    probe.output_power.dbm == lower.output_power.dbm
                    and probe.source_power.dbm > lower.source_power.dbm
                )
            ):
                lower = probe
        elif probe.output_power.dbm > target_dbm:
            if (
                upper is None
                or probe.output_power.dbm < upper.output_power.dbm
                or (
                    probe.output_power.dbm == upper.output_power.dbm
                    and probe.source_power.dbm < upper.source_power.dbm
                )
            ):
                upper = probe
    return lower, upper


def is_measured(probes: list[DriverMappingProbe], source_power: float) -> bool:
    """某个源功率是否已经测过（含浮点 epsilon，避免重复下发同一点）。"""
    return any(
        abs(probe.source_power.dbm - source_power)
        <= DRIVER_MAPPING_SOURCE_EPSILON_DB
        for probe in probes
    )


def slope_hint(probes: list[DriverMappingProbe], gain_estimate_db: float) -> float:
    """从最近的正斜率实测段估计推进步长，失败时退回驱放预估增益。"""
    ordered = sorted(probes, key=lambda probe: probe.source_power.dbm)
    for left, right in reversed(list(zip(ordered, ordered[1:]))):
        delta_source = right.source_power.dbm - left.source_power.dbm
        if delta_source <= DRIVER_MAPPING_SOURCE_EPSILON_DB:
            continue
        slope = (right.output_power.dbm - left.output_power.dbm) / delta_source
        if slope > 0.0:
            return max(slope, DRIVER_MAPPING_MIN_SLOPE)
    return max(abs(gain_estimate_db), DRIVER_MAPPING_MIN_SLOPE)


def widest_unmeasured_bracket_gap(
    lower: DriverMappingProbe,
    upper: DriverMappingProbe,
    probes: list[DriverMappingProbe],
) -> float | None:
    """返回目标输出 bracket 内最大的未测源功率间隔中点。"""
    left = min(lower.source_power.dbm, upper.source_power.dbm)
    right = max(lower.source_power.dbm, upper.source_power.dbm)
    points = sorted(
        {
            left,
            right,
            *(
                probe.source_power.dbm
                for probe in probes
                if left < probe.source_power.dbm < right
            ),
        }
    )
    widest_midpoint: float | None = None
    widest_gap = DRIVER_MAPPING_SOURCE_EPSILON_DB
    for start, stop in zip(points, points[1:]):
        gap = stop - start
        if gap <= widest_gap:
            continue
        midpoint = (start + stop) / 2.0
        if is_measured(probes, midpoint):
            continue
        widest_gap = gap
        widest_midpoint = midpoint
    return widest_midpoint


def find_unused_hit(
    probes: list[DriverMappingProbe], target_dbm: float
) -> DriverMappingProbe | None:
    """返回最接近目标的未分配命中读数；没有独立可用读数时返回 ``None``。"""
    tolerance = DRIVER_MAPPING_HIT_TOLERANCE_DB + DRIVER_MAPPING_SOURCE_EPSILON_DB
    candidates = [
        probe
        for probe in probes
        if not probe.used
        and abs(probe.output_power.dbm - target_dbm) <= tolerance
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda probe: abs(probe.output_power.dbm - target_dbm),
    )


def next_source(
    probes: list[DriverMappingProbe],
    target_dbm: float,
    *,
    source_power_max_dbm: float,
    gain_estimate_db: float,
) -> SourceSearchDecision:
    """为当前目标决策下一个源功率；界内没有新候选时抛出搜索终态。"""
    lower, upper = bracket(probes, target_dbm)
    candidates: list[float] = []
    direction = 1.0
    if lower is not None and upper is not None:
        # 目标两侧都有实测点：在区间内二分，接近目标时区间会自然收缩。
        middle = (lower.source_power.dbm + upper.source_power.dbm) / 2.0
        candidates = [
            middle,
            (lower.source_power.dbm + middle) / 2.0,
            (middle + upper.source_power.dbm) / 2.0,
        ]
    else:
        if lower is not None:
            reference = lower
        elif upper is not None:
            reference = upper
        else:
            reference = min(
                probes,
                key=lambda probe: abs(probe.output_power.dbm - target_dbm),
            )
        error = target_dbm - reference.output_power.dbm
        step = abs(error) / slope_hint(probes, gain_estimate_db)
        step = min(
            max(step, DRIVER_MAPPING_MIN_STEP_DB),
            DRIVER_MAPPING_MAX_STEP_DB,
        )
        direction = 1.0 if error > 0 else -1.0
        candidates = [
            reference.source_power.dbm + direction * step * factor
            for factor in (1.0, 0.5, 1.5)
        ]
    for candidate in candidates:
        bounded = min(
            max(candidate, DRIVER_MAPPING_SOURCE_MIN_DBM),
            source_power_max_dbm,
        )
        if not is_measured(probes, bounded):
            return SourceSearchDecision(bounded, tuple(candidates))
    # 测量噪声可能使“最接近目标”的上下点不变。此时中点和两个四分点即使都已测过，
    # 整个合法区间仍可能有未测功率；不能把候选重用误报成“无有效进展”。
    if lower is not None and upper is not None:
        fallback = widest_unmeasured_bracket_gap(lower, upper, probes)
        if fallback is not None:
            return SourceSearchDecision(
                fallback,
                tuple(candidates),
                fallback="bracket_gap",
                bracket_source_dbm=(
                    min(lower.source_power.dbm, upper.source_power.dbm),
                    max(lower.source_power.dbm, upper.source_power.dbm),
                ),
            )
    else:
        # 尚未形成输出 bracket 时，若局部模型连续给出已测过的源功率，从已测轨迹
        # 沿目标方向的前沿最多推进一个最大步长。仍受硬下限、驱放最大输入和源
        # 功率上限约束；到达边界才报告真正无进展。
        frontier = (
            max(probe.source_power.dbm for probe in probes)
            if direction > 0
            else min(probe.source_power.dbm for probe in probes)
        )
        boundary = (
            source_power_max_dbm
            if direction > 0
            else DRIVER_MAPPING_SOURCE_MIN_DBM
        )
        available = abs(boundary - frontier)
        if available > DRIVER_MAPPING_SOURCE_EPSILON_DB:
            fallback = frontier + direction * min(
                available, DRIVER_MAPPING_MAX_STEP_DB
            )
            if not is_measured(probes, fallback):
                return SourceSearchDecision(
                    fallback,
                    tuple(candidates),
                    fallback="frontier",
                )
    raise DriverMappingSearchExhausted(
        kind="no_progress", candidates=tuple(candidates)
    )


def search_target(
    probes: list[DriverMappingProbe],
    target_dbm: float,
    *,
    source_power_max_dbm: float,
    gain_estimate_db: float,
    max_attempts: int,
    measure: Callable[[float], DriverMappingProbe],
    on_source_selected: Callable[[SourceSearchDecision], None] | None = None,
) -> DriverMappingProbe:
    """按搜索决策通过 ``measure`` 回调取得新探测，直到命中或达到测量上限。

    ``measure`` 是服务注入的硬件适配：它负责下发源功率、等待稳定、读取频谱仪、
    发布实时事件并检查取消边界，返回本次实测探测点。搜索循环负责把返回的探测点
    登记进 ``probes``（同一个对象已登记时不再重复追加），因此回调不需要也不应该
    依赖外部列表的副作用。``on_source_selected`` 让服务在真正下发前记录候选回退
    告警，本模块自身不写日志。取消异常由 ``measure`` 原样上抛，搜索不会吞掉或
    改写它。
    """
    attempts = 0
    tolerance = DRIVER_MAPPING_HIT_TOLERANCE_DB + DRIVER_MAPPING_SOURCE_EPSILON_DB
    while attempts < max_attempts:
        decision = next_source(
            probes,
            target_dbm,
            source_power_max_dbm=source_power_max_dbm,
            gain_estimate_db=gain_estimate_db,
        )
        if on_source_selected is not None:
            on_source_selected(decision)
        probe = measure(decision.source_power)
        # 搜索轨迹的唯一写入者：回调只返回读数，避免“回调未追加时重复下发同一
        # 源功率”；已经由回调登记的同一对象不会重复登记。
        if not any(item is probe for item in probes):
            probes.append(probe)
        attempts += 1
        if abs(probe.output_power.dbm - target_dbm) <= tolerance:
            return probe
    lower, upper = bracket(probes, target_dbm)
    bracket_source_dbm: tuple[float, float] | None = None
    if lower is not None and upper is not None:
        bracket_source_dbm = (
            lower.source_power.dbm,
            upper.source_power.dbm,
        )
    raise DriverMappingSearchExhausted(
        kind="attempt_limit",
        bracket_source_dbm=bracket_source_dbm,
    )
