"""测试方案（``test_plan``）的离线校验。

归属：domain。只依赖标准库与同包的类型/模型/共享校验模块，
不读写文件、不导入基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Tuple, Union

from domain.configuration.plan import TestPlan
from domain.configuration.power import (
    CHANNEL_SETTING_FIELDS,
    DRIVER_GAIN_FIELD,
    DRIVER_MAX_INPUT_POWER_FIELD,
    INPUT_POWER_REFERENCE,
    LEGACY_POWER_SCAN_FIELDS,
    POWER_REFERENCE_REQUIRED_MESSAGE,
    POWER_SCAN_PLAN_FIELDS,
    SETTLE_DELAY_KEY,
    SIGNAL_SOURCE_REFERENCE_FIELD,
    SUPPORTED_COMPRESSION_POINTS,
    power_scan_boundary_tolerance,
)
from domain.configuration.serialization import _mapping_value
from domain.configuration.types import ConfigIssue, ConfigValidationResult
from domain.configuration.versions import SUPPORTED_SCHEMA_VERSION
from domain.configuration.validation_common import (
    _as_test_plan,
    _finite_list,
    _is_finite_number,
    _number,
    _validate_driver_mode,
    _validate_route_shape,
    _validate_version,
    validate_settle_delay_seconds,
)


def validate_test_plan(plan: Union[TestPlan, Mapping[str, Any]]) -> ConfigValidationResult:
    plan = _as_test_plan(plan)
    errors: List[ConfigIssue] = []
    warnings: List[ConfigIssue] = []
    error = lambda path, message: errors.append(ConfigIssue("error", path, message))

    _validate_version(plan.schema_version, "schema_version", error)
    for field_name, value, expected in (
        ("frequencies.unit", plan.frequency_unit, "GHz"),
        ("signal_source.unit", plan.power_unit, "dBm"),
        ("attenuator.unit", plan.attenuator_unit, "dB"),
    ):
        if value != expected:
            error(field_name, f"当前仅支持 {expected}，收到 {value!r}")
    if not isinstance(plan.template, bool):
        error("template", "必须是布尔值")
    if plan.template:
        error("template", "模板不能直接作为正式运行方案")
    if not isinstance(plan.driver_enabled, bool):
        error("driver_mode.enabled", "必须是布尔值")
    _validate_power_reference(plan, error)
    if plan.driver_gain_estimate_db is not None:
        _number(
            plan.driver_gain_estimate_db,
            f"driver_mode.{DRIVER_GAIN_FIELD}",
            error,
        )
    if plan.driver_max_input_power is not None:
        _number(
            plan.driver_max_input_power,
            f"driver_mode.{DRIVER_MAX_INPUT_POWER_FIELD}",
            error,
        )
    elif plan.driver_enabled is True:
        # 驱动模式必须有源功率硬上限，保存与创建运行都按同一个判据拒绝。
        error(
            f"driver_mode.{DRIVER_MAX_INPUT_POWER_FIELD}",
            "驱动模式启用时必须配置驱放最大输入功率，以限制信号源输出设定值",
        )
    _finite_list(plan.frequencies, "frequencies.values", error, positive=True)
    if not plan.frequencies:
        error("frequencies.values", "必须是非空列表")
    else:
        numeric_frequencies = [float(item) for item in plan.frequencies if _is_finite_number(item)]
        if len(set(numeric_frequencies)) != len(numeric_frequencies):
            error("frequencies.values", "不能包含重复频率")
    _validate_power_scan(plan, error)
    if plan.compression_point not in SUPPORTED_COMPRESSION_POINTS:
        error("compression_point.type", "必须是 1dB、3dB 或 5dB")
    _number(plan.attenuator_value, "attenuator.value", error, non_negative=True)
    _number(plan.max_input_power, "dut.max_input_power", error)
    if isinstance(plan.other_parameters, Mapping) and SETTLE_DELAY_KEY in plan.other_parameters:
        try:
            validate_settle_delay_seconds(plan.other_parameters[SETTLE_DELAY_KEY])
        except ValueError as issue:
            error(f"other_parameters.{SETTLE_DELAY_KEY}", str(issue))
    # 当前版本不能再写 1.0 的角色化电源字段：两套结构同时存在就没有唯一来源。
    if "power_roles" in _mapping_value(plan.raw.get("dut")) or "power_channels" in _mapping_value(plan.raw.get("dut")):
        error("dut.power_roles", "当前版本不再写 power_roles/power_channels；电源参数只写 channel_settings")
    if "power_roles" in _mapping_value(plan.raw.get("driver_mode")) or "power_channels" in _mapping_value(plan.raw.get("driver_mode")):
        error("driver_mode.power_roles", "当前版本不再写 power_roles/power_channels；电源参数只写 channel_settings")
    for section_path, section in (
        ("dut", _mapping_value(plan.raw.get("dut"))),
        ("driver_mode", _mapping_value(plan.raw.get("driver_mode"))),
    ):
        raw_settings = section.get("channel_settings")
        if raw_settings is not None and not isinstance(raw_settings, list):
            error(f"{section_path}.channel_settings", "必须是列表")
    _validate_channel_settings(plan.channel_settings, "dut.channel_settings", error)
    _validate_channel_settings(
        plan.driver_channel_settings, "driver_mode.channel_settings", error
    )
    _validate_drain_routes(plan.drain_channel, "dut.drain_channel", error)
    _validate_driver_mode(
        plan.driver_enabled,
        plan.driver_channel_settings,
        error,
        path="driver_mode.channel_settings",
    )
    return ConfigValidationResult(errors=errors, warnings=warnings)


def _validate_power_scan(plan: TestPlan, error: Any) -> None:
    """按版本校验功率扫描：1.2 只接受计划列表，1.1 保持历史标量形状。

    1.2 的唯一正式来源是 ``signal_source.power_scan_plans``；同一份文档里再出现
    ``start_power`` / ``stop_power`` / ``step`` 就说明存在两个来源，直接报告而不是
    选择其中一个继续运行。
    """
    if plan.schema_version == SUPPORTED_SCHEMA_VERSION:
        _validate_power_scan_plans(plan, error)
        return
    start = _number(plan.start_power, "signal_source.start_power", error)
    stop = _number(plan.stop_power, "signal_source.stop_power", error)
    _number(plan.power_step, "signal_source.step", error, positive=True)
    if start is not None and stop is not None and start > stop:
        error("signal_source", "start_power 不能大于 stop_power")


_POWER_SCAN_PLAN_FIELDS = frozenset(POWER_SCAN_PLAN_FIELDS)


def _validate_power_scan_plans(plan: TestPlan, error: Any) -> None:
    """校验 1.2 的多段计划：结构、数值、连续性、DUT 上限。

    错误路径统一指向具体段：``signal_source.power_scan_plans[N]``（或它的子字段），
    连续性错误指向后一段，便于页面把问题标到相邻两行。相邻计划的“首尾相接”与点位
    生成共用 :func:`power_scan_boundary_tolerance`，所以容差内的浮点误差不会误报。
    """
    raw_signal = _mapping_value(plan.raw.get("signal_source"))
    legacy_keys = [key for key in LEGACY_POWER_SCAN_FIELDS if key in raw_signal]
    if not legacy_keys:
        # 程序内直接构造的 TestPlan 没有 raw 文档，只能靠构造期记录的冲突；
        # 两条路径的结论一致：不选择其中一个来源继续。
        legacy_keys = list(plan.conflicting_scan_scalars)
    if legacy_keys:
        error(
            "signal_source",
            "1.2 的功率扫描只写 power_scan_plans；不能再写 " + "、".join(legacy_keys),
        )
    raw_plans = raw_signal.get("power_scan_plans")
    if "power_scan_plans" in raw_signal and not isinstance(raw_plans, (list, tuple)):
        error("signal_source.power_scan_plans", "必须是列表")
        return
    plans = plan.power_scan_plans
    if not plans:
        error(
            "signal_source.power_scan_plans",
            "必须是非空列表：至少需要一段功率扫描计划",
        )
        return

    bounds: List[Tuple[Optional[float], Optional[float]]] = []
    for index, item in enumerate(plans):
        path = f"signal_source.power_scan_plans[{index}]"
        raw_item = (
            raw_plans[index]
            if isinstance(raw_plans, (list, tuple)) and index < len(raw_plans)
            else None
        )
        if raw_item is not None and not isinstance(raw_item, Mapping):
            error(path, "功率扫描计划必须是 {start_power, step, stop_power} 对象")
            bounds.append((None, None))
            continue
        if isinstance(raw_item, Mapping):
            unknown = {
                key for key in raw_item if key not in _POWER_SCAN_PLAN_FIELDS
            }
            if unknown:
                error(
                    path,
                    "不能包含未知字段: "
                    + "、".join(sorted(str(key) for key in unknown)),
                )
        start = _number(item.start_power, f"{path}.start_power", error)
        _number(item.step, f"{path}.step", error, positive=True)
        stop = _number(item.stop_power, f"{path}.stop_power", error)
        if start is not None and stop is not None and start > stop:
            error(path, "start_power 不能大于 stop_power")
        bounds.append((start, stop))

    # 相邻计划必须首尾相接：后一段起点等于前一段终点，公共边界只保留一次。
    for index in range(len(bounds) - 1):
        previous_stop = bounds[index][1]
        following_start = bounds[index + 1][0]
        if previous_stop is None or following_start is None:
            continue
        tolerance = power_scan_boundary_tolerance(previous_stop, following_start)
        path = f"signal_source.power_scan_plans[{index + 1}]"
        if following_start > previous_stop + tolerance:
            error(
                path,
                f"与前一段存在空档：第 {index + 1} 段终止功率 {previous_stop:g}dBm，"
                f"本段起始功率 {following_start:g}dBm；相邻计划必须首尾相接",
            )
        elif following_start < previous_stop - tolerance:
            error(
                path,
                f"与前一段重叠：第 {index + 1} 段终止功率 {previous_stop:g}dBm，"
                f"本段起始功率 {following_start:g}dBm；只允许共享一个边界点",
            )

    # DUT 最大输入是最终硬上限：有效上限取最后一段终点与 DUT 上限的较小值。
    first_start = bounds[0][0]
    last_stop = bounds[-1][1]
    if (
        first_start is not None
        and last_stop is not None
        and _is_finite_number(plan.max_input_power)
    ):
        limit = float(plan.max_input_power)
        upper = min(last_stop, limit)
        if first_start > upper + power_scan_boundary_tolerance(first_start, upper):
            error(
                "signal_source.power_scan_plans[0].start_power",
                f"起始功率 {first_start:g}dBm 高于有效上限 {upper:g}dBm"
                f"（最后一段终止 {last_stop:g}dBm 与 DUT 最大输入 {limit:g}dBm 取较小值）",
            )


def _validate_power_reference(plan: TestPlan, error: Any) -> None:
    """校验起止功率的语义标记。

    当前配置必须声明 ``signal_source.power_reference == "dut_input"``；缺少标记是
    错误，不再提供兼容提示。
    """
    reference = plan.power_reference
    path = f"signal_source.{SIGNAL_SOURCE_REFERENCE_FIELD}"
    if reference is None:
        error(path, POWER_REFERENCE_REQUIRED_MESSAGE)
        return
    if reference != INPUT_POWER_REFERENCE:
        error(
            path,
            f"功率范围语义必须是 {INPUT_POWER_REFERENCE!r}（主功放输入功率），"
            f"收到 {reference!r}",
        )


def _validate_drain_routes(
    value: Any,
    path: str,
    error: Any,
) -> tuple[tuple[tuple[str, str], str], ...]:
    """校验漏极字段的形状，返回 ``((supply_id, channel), 字段路径), ...``。

    ``drain_channel`` 既接受单条 ``{supply_id, channel}`` 对象（旧配置），也接受
    对象列表（配置页多选 ``Cal.`` 时写出的形状）。``None`` 与空列表都表示未配置；
    重复路由会让直流功率重复计算，因此按错误报告。
    """
    if value is None:
        return ()
    if isinstance(value, Mapping):
        items = ((value, path),)
    elif isinstance(value, (list, tuple)):
        items = tuple((item, f"{path}[{index}]") for index, item in enumerate(value))
    else:
        error(path, "漏极通道必须是 {supply_id, channel} 对象或对象列表")
        return ()
    routes: list[tuple[tuple[str, str], str]] = []
    seen: set[tuple[str, str]] = set()
    for item, item_path in items:
        route = _validate_route_shape(item, item_path, error)
        if route is None:
            continue
        if route in seen:
            error(item_path, "漏极通道不能重复")
            continue
        seen.add(route)
        routes.append((route, item_path))
    return tuple(routes)


def _validate_channel_settings(values: List[Any], path: str, error: Any) -> None:
    """校验 ``channel_settings`` 的形状：平铺路由 + 参数，路由不得重复。

    这里只回答“这条记录能不能被当成一条物理路由”；工作值是否可读由
    :func:`_validate_current_power_configuration` 按上电顺序判定。
    """
    if not isinstance(values, list):
        error(path, "必须是列表")
        return
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(values):
        item_path = f"{path}[{index}]"
        route = _validate_route_shape(
            item, item_path, error, allowed_extra=CHANNEL_SETTING_FIELDS
        )
        if route is None:
            continue
        if route in seen:
            error(f"{item_path}.channel", f"通道重复分配: {route[0]}/{route[1]}")
        seen.add(route)


# 便于调用方使用更短的通用名称。
validate_plan = validate_test_plan
