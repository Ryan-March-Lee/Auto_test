"""主功放扫描计划的纯计算与信号源功率范围预检。

主功放在打开 RF 之前必须先确定**整组**扫描点：驱动模式直接消费驱动映射阶段
已经生成的目标表，无驱动模式把每个目标 DUT 输入按线①反算成信号源设定。任何一个
点不可用（目标表缺频点、源功率越界）都必须在任何仪器动作之前失败，不能等到扫到
一半才由驱动拒绝而留下半成品运行。

本模块只做计划计算与预检：

- 不读取配置或运行文件，不接触仪器，不发布事件，也不写诊断；
- 不排序、不过滤、不自行补点；目标点顺序来自已校验的目标表或共享点位生成器；
- 只把值对象与正式 DTO 当作输入输出边界，硬件动作、取消边界和清理仍由
  :class:`application.measurements.amplifier_service.AmplifierMeasurementService` 负责。

信号源可设范围在这里定义唯一一份：驱动映射搜索的起点/终点约束和无驱动模式的
“目标 DUT 输入 + 线①”预检共用同一组常量，不各写一份。epsilon 只吸收浮点误差：
落在 epsilon 内的点会被收敛到边界，超过 epsilon 的真实越界照常失败。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import NamedTuple

from application.dto.amplifier_inputs import (
    AmplifierInputError,
    AmplifierMeasurementInputs,
)
from application.dto.measurement_results import DriverMappingTargetPoint
from domain.measurement.values import CableLossTable, Frequency, PowerDbm
from domain.resume.models import PlannedMeasurementGrid, STAGE_AMPLIFIER

__all__ = [
    "SIGNAL_SOURCE_POWER_MAX_DBM",
    "SIGNAL_SOURCE_POWER_MIN_DBM",
    "SIGNAL_SOURCE_POWER_EPSILON_DB",
    "AmplifierScanPoint",
    "pending_amplifier_resume_frequencies",
    "plan_amplifier_run_points",
    "plan_amplifier_scan_points",
    "planned_amplifier_grid",
    "require_driver_source_power_in_range",
    "require_source_power_in_range",
]

# 信号源可设定的功率范围（dBm）。驱动映射用它约束搜索起点/终点，无驱动模式在
# 打开 RF 之前用同一范围预检“目标 DUT 输入 + 线①”反算出的源功率。
SIGNAL_SOURCE_POWER_MIN_DBM = -100.0
SIGNAL_SOURCE_POWER_MAX_DBM = 20.0
SIGNAL_SOURCE_POWER_EPSILON_DB = 1e-9


class AmplifierScanPoint(NamedTuple):
    """一个待下发的扫描点。

    字段顺序与历史服务内的三元组一致，便于保持调用方的解包顺序：

    - ``target_input_power``：目标 DUT 输入功率；
    - ``source_power``：实际下发给信号源的设定值；
    - ``driver_output_power``：驱动模式下插值得到的驱放输出，无驱动模式为 ``None``。
    """

    target_input_power: PowerDbm
    source_power: PowerDbm
    driver_output_power: PowerDbm | None


def require_source_power_in_range(
    frequency: Frequency,
    points: tuple[tuple[PowerDbm, PowerDbm], ...],
) -> tuple[tuple[PowerDbm, PowerDbm], ...]:
    """在打开 RF 前校验并收敛整组无驱动目标点反算出的信号源功率。

    ``points`` 是 ``(目标 DUT 输入, 反算源功率)``。信号源只能设定
    ``[SIGNAL_SOURCE_POWER_MIN_DBM, SIGNAL_SOURCE_POWER_MAX_DBM]`` 内的功率；越界
    必须在任何仪器动作之前失败，不能等到某个点扫到一半才由驱动拒绝。

    允许边界上的浮点误差，但不把误差量级的值原样下发：落在 epsilon 内的点会被
    收敛到边界，返回值因此保证每个源功率都在硬件可设范围内。调用方必须使用返回
    的点列下发，才能让“预检通过”与“实际可设定”保持一致。
    """
    lower = SIGNAL_SOURCE_POWER_MIN_DBM - SIGNAL_SOURCE_POWER_EPSILON_DB
    upper = SIGNAL_SOURCE_POWER_MAX_DBM + SIGNAL_SOURCE_POWER_EPSILON_DB
    normalized: list[tuple[PowerDbm, PowerDbm]] = []
    for target, source in points:
        if not lower <= source.dbm <= upper:
            raise AmplifierInputError(
                "信号源设定功率超出可设范围："
                f"{frequency.ghz:g} GHz 上目标 DUT 输入 {target.dbm:g} dBm "
                f"按线①反算得源功率 {source.dbm:g} dBm，"
                f"允许范围 [{SIGNAL_SOURCE_POWER_MIN_DBM:g}, "
                f"{SIGNAL_SOURCE_POWER_MAX_DBM:g}] dBm"
            )
        bounded = min(
            max(source.dbm, SIGNAL_SOURCE_POWER_MIN_DBM),
            SIGNAL_SOURCE_POWER_MAX_DBM,
        )
        normalized.append((target, PowerDbm(bounded)))
    return tuple(normalized)


def require_driver_source_power_in_range(
    frequency: Frequency,
    points: tuple[tuple[PowerDbm, PowerDbm], ...],
) -> tuple[tuple[PowerDbm, PowerDbm], ...]:
    """在打开 RF 前校验驱动映射目标表给出的信号源设定。

    ``points`` 是 ``(目标 DUT 输入, 目标表源功率)``。驱动映射的目标表可能在导入前
    由另一次运行生成，配置页或旧运行目录不会替它校验信号源硬件上限；正式扫描仍
    必须落在与无驱动反算相同的 ``[SIGNAL_SOURCE_POWER_MIN_DBM,
    SIGNAL_SOURCE_POWER_MAX_DBM]`` 内。否则会在扫描中途才由信号源拒绝，或把超出
    硬件能力的设定下发到设备。
    """
    lower = SIGNAL_SOURCE_POWER_MIN_DBM - SIGNAL_SOURCE_POWER_EPSILON_DB
    upper = SIGNAL_SOURCE_POWER_MAX_DBM + SIGNAL_SOURCE_POWER_EPSILON_DB
    normalized: list[tuple[PowerDbm, PowerDbm]] = []
    for target, source in points:
        if not lower <= source.dbm <= upper:
            raise AmplifierInputError(
                "驱动映射目标表给出的信号源设定功率超出可设范围："
                f"{frequency.ghz:g} GHz 上目标 DUT 输入 {target.dbm:g} dBm 对应的"
                f"源功率 {source.dbm:g} dBm，允许范围 "
                f"[{SIGNAL_SOURCE_POWER_MIN_DBM:g}, "
                f"{SIGNAL_SOURCE_POWER_MAX_DBM:g}] dBm；"
                "请按当前源功率上限重新执行驱动映射或降低目标输入"
            )
        bounded = min(
            max(source.dbm, SIGNAL_SOURCE_POWER_MIN_DBM),
            SIGNAL_SOURCE_POWER_MAX_DBM,
        )
        normalized.append((target, PowerDbm(bounded)))
    return tuple(normalized)


def plan_amplifier_scan_points(
    inputs: AmplifierMeasurementInputs,
    frequency: Frequency,
    *,
    loss_table: CableLossTable,
    driver_targets: Mapping[Frequency, Sequence[DriverMappingTargetPoint]],
) -> tuple[AmplifierScanPoint, ...]:
    """确定单个频点的整组扫描点；任何失败都发生在仪器动作之前。

    驱动模式只读取已完成并已校验的目标映射：``driver_targets`` 由
    :func:`application.measurements.driver_target_grid.require_driver_target_grid`
    在构造阶段产出，顺序、数量和功率已与配置生成的目标 DUT 点逐点对齐，这里不再
    过滤、排序或补点。无驱动模式把每个目标 DUT 输入按线①反算成源功率，并对整组
    点做范围预检。

    返回的 ``AmplifierScanPoint`` 序列就是服务下发的唯一来源：预检通过后调用方
    必须使用返回的源功率，不能再用预检前的原值，否则“预检通过”与“实际可设定”
    可能不一致。
    """
    if not isinstance(inputs, AmplifierMeasurementInputs):
        raise TypeError(
            "plan_amplifier_scan_points 的输入必须是 "
            f"AmplifierMeasurementInputs，收到 {type(inputs).__name__}"
        )
    if not isinstance(loss_table, CableLossTable):
        raise TypeError(
            "plan_amplifier_scan_points 的线损表必须是 CableLossTable，"
            f"收到 {type(loss_table).__name__}"
        )
    if inputs.driver_enabled:
        targets = driver_targets.get(frequency)
        if targets is None:
            raise AmplifierInputError(
                f"驱动映射目标表缺少测试频率 {frequency.key} 的目标点"
            )
        driver_points = tuple(
            (PowerDbm(point.target_input_power_dbm), PowerDbm(point.source_power_dbm))
            for point in targets
        )
        checked = require_driver_source_power_in_range(frequency, driver_points)
        return tuple(
            AmplifierScanPoint(
                target,
                source,
                PowerDbm(point.driver_output_power_dbm),
            )
            for (target, source), point in zip(checked, targets)
        )
    cable1 = loss_table.profile_at(frequency).dut_input_path_loss()
    reverse_calculated = tuple(
        (target, PowerDbm(target.dbm + cable1.db))
        for target in inputs.target_input_powers
    )
    checked = require_source_power_in_range(frequency, reverse_calculated)
    return tuple(
        AmplifierScanPoint(target, source, None)
        for target, source in checked
    )


def plan_amplifier_run_points(
    inputs: AmplifierMeasurementInputs,
    *,
    loss_table: CableLossTable,
    driver_targets: Mapping[Frequency, Sequence[DriverMappingTargetPoint]],
) -> Mapping[Frequency, tuple[AmplifierScanPoint, ...]]:
    """在整次运行开始前确定全部频点的扫描点。

    正式主功放可能配置多个测试频点。逐个频点计划会在第一个频点完成硬件动作后才
    暴露后一个频点的目标表或源功率问题，留下“已经上电、扫了一半”的半成品运行。
    这里一次计算整次运行，把全部失败挡在任何电源、RF 或测量动作之前。
    """
    if not isinstance(inputs, AmplifierMeasurementInputs):
        raise TypeError(
            "plan_amplifier_run_points 的输入必须是 "
            f"AmplifierMeasurementInputs，收到 {type(inputs).__name__}"
        )
    plans: dict[Frequency, tuple[AmplifierScanPoint, ...]] = {}
    for frequency in inputs.frequencies:
        plans[frequency] = plan_amplifier_scan_points(
            inputs,
            frequency,
            loss_table=loss_table,
            driver_targets=driver_targets,
        )
    return MappingProxyType(plans)


def planned_amplifier_grid(
    inputs: AmplifierMeasurementInputs, stage_task_id: str
) -> PlannedMeasurementGrid:
    """由冻结输入构造主功放续测计划网格（纯计算，不接触存储或仪器）。"""
    if not isinstance(inputs, AmplifierMeasurementInputs):
        raise TypeError("inputs 必须是 AmplifierMeasurementInputs")
    if not isinstance(stage_task_id, str) or not stage_task_id.strip():
        raise TypeError("stage_task_id 必须是非空字符串")
    return PlannedMeasurementGrid(
        stage_task_id=stage_task_id,
        stage=STAGE_AMPLIFIER,
        frequencies=tuple(float(item.ghz) for item in inputs.frequencies),
        power_points_dbm=tuple(float(item.dbm) for item in inputs.target_input_powers),
    )


def pending_amplifier_resume_frequencies(
    grid: PlannedMeasurementGrid,
    closed_frequencies: Iterable[float],
    *,
    protection_frequency_ghz: float | None = None,
) -> tuple[Frequency, ...]:
    """计算续测待扫频点顺序：保护触发频点优先重扫，其余按冻结网格顺序。

    - 已在 ``closed_frequencies`` 中的频点跳过（保护触发频点即使先前有旧闭合
      轮也必须按裁决新建轮次重扫，因此 ``protection_frequency_ghz`` 不跳过）；
    - 未闭合频点包含从未开始或仅有中断/保护/被替代旧点的频点。
    """
    if not isinstance(grid, PlannedMeasurementGrid) or grid.stage != STAGE_AMPLIFIER:
        raise TypeError("grid 必须是主功放 PlannedMeasurementGrid")
    closed = {float(value) for value in closed_frequencies}
    pending = [
        frequency
        for frequency in grid.frequencies
        if float(frequency) not in closed
    ]
    if protection_frequency_ghz is not None:
        target = float(protection_frequency_ghz)
        pending = [
            frequency
            for frequency in pending
            if abs(float(frequency) - target) > 1e-9
        ]
        ordered: list[float] = [target, *pending]
    else:
        ordered = pending
    return tuple(Frequency.from_ghz(value) for value in ordered)
