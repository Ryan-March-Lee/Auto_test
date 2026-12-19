"""单次运行资源映射（``run_mapping``）的离线校验。

归属：domain。只依赖标准库与同包的类型/模型/共享校验模块，
不读写文件、不导入基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Union

from domain.configuration.mapping import (
    InstrumentMapping,
    RunResourceMapping,
)
from domain.configuration.power import (
    LEGACY_POWER_SUPPLY_KEY,
    MAX_INTER_CHANNEL_DELAY_S,
    POWER_SUPPLIES_KEY,
)
from domain.configuration.serialization import _mapping_value
from domain.configuration.types import ConfigIssue, ConfigValidationResult
from domain.configuration.validation_common import (
    _as_run_mapping,
    _is_finite_number,
    _required_text,
    _validate_route_shape,
    _validate_version,
)


def validate_run_mapping(mapping: Union[RunResourceMapping, Mapping[str, Any]]) -> ConfigValidationResult:
    mapping = _as_run_mapping(mapping)
    errors: List[ConfigIssue] = []
    warnings: List[ConfigIssue] = []
    error = lambda path, message: errors.append(ConfigIssue("error", path, message))

    _validate_version(mapping.schema_version, "schema_version", error)
    if not isinstance(mapping.template, bool):
        error("template", "必须是布尔值")
    if mapping.template:
        error("template", "模板不能直接作为正式运行映射")
    if not isinstance(mapping.driver_enabled, bool):
        error("driver_mode.enabled", "必须是布尔值")
    # 电源是集合：不再要求单数 ``instruments.power_supply``，改为校验电源集合本身。
    _validate_identity_field_conflicts(mapping, error)
    for name in ("signal_generator", "spectrum_analyzer"):
        instrument = mapping.instruments.get(name)
        if instrument is None:
            error(f"instruments.{name}", "缺少仪器配置")
            continue
        _required_text(instrument.model, f"instruments.{name}.model", error)
        _required_text(instrument.visa_address, f"instruments.{name}.visa_address", error)
    _validate_power_supplies(mapping, error)
    if "dut_power_channels" in mapping.raw:
        error("dut_power_channels", "当前版本不再写 dut_power_channels；上电顺序只写 dut_power_plan")
    if "power_channels" in _mapping_value(mapping.raw.get("driver_mode")):
        error("driver_mode.power_channels", "当前版本不再写 power_channels；上电顺序只写 power_plan")
    dut_sequence = _validate_plan_document(
        mapping.dut_power_plan, "dut_power_plan", error
    )
    driver_sequence = _validate_plan_document(
        mapping.driver_power_plan, "driver_mode.power_plan", error
    )
    overlap = set(dut_sequence or ()) & set(driver_sequence or ())
    if overlap:
        error(
            "driver_mode.power_plan.power_sequence",
            "DUT 和驱动功放不能重复使用通道: "
            + ", ".join(f"{supply_id}/{channel}" for supply_id, channel in sorted(overlap)),
        )
    _validate_driver_plan(
        mapping.driver_enabled,
        driver_sequence,
        error,
    )
    return ConfigValidationResult(errors=errors, warnings=warnings)


def _validate_plan_document(
    value: Any, path: str, error: Any
) -> Optional[tuple[tuple[str, str], ...]]:
    """校验 1.1 冻结上电计划的形状，返回 ``((supply_id, channel), ...)``。

    ``power_sequence`` 与 ``inter_channel_delay_s`` 必须同时出现；缺键按形状错误报告，
    不用空序列/0.0 补全。顺序保留，重复路由与越界间隔一律失败。
    """
    if not isinstance(value, Mapping):
        error(path, "上电计划必须是对象")
        return None
    unknown = {
        key for key in value if key not in {"power_sequence", "inter_channel_delay_s"}
    }
    if unknown:
        error(path, "不能包含未知字段: " + "、".join(sorted(str(key) for key in unknown)))
    missing = [
        key for key in ("power_sequence", "inter_channel_delay_s") if key not in value
    ]
    if missing:
        for key in missing:
            error(f"{path}.{key}", "缺少必需字段")
        return None
    sequence = value["power_sequence"]
    if not isinstance(sequence, list):
        error(f"{path}.power_sequence", "必须是列表")
        return None
    routes: List[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(sequence):
        item_path = f"{path}.power_sequence[{index}]"
        route = _validate_route_shape(item, item_path, error)
        if route is None:
            continue
        if route in seen:
            error(f"{path}.power_sequence", f"同一物理通道不能重复: {route[0]}/{route[1]}")
            continue
        seen.add(route)
        routes.append(route)
    delay = value["inter_channel_delay_s"]
    if not _is_finite_number(delay):
        error(f"{path}.inter_channel_delay_s", "必须是有限数值（秒）")
    elif float(delay) < 0 or float(delay) > MAX_INTER_CHANNEL_DELAY_S:
        error(
            f"{path}.inter_channel_delay_s",
            f"必须在 0 到 {MAX_INTER_CHANNEL_DELAY_S:g} 秒之间",
        )
    return tuple(routes)


def _validate_driver_plan(
    enabled: Any, sequence: Optional[tuple[tuple[str, str], ...]], error: Any
) -> None:
    """驱放冻结计划与 ``enabled`` 一致（规则 7 的正式段版本）。

    空序列是合法状态：它表示驱放由自带电源供电，本系统不控制其电源。
    """
    if sequence is None:
        return
    if enabled is not True and sequence:
        error("driver_mode.power_plan", "驱放测试模式关闭时不能配置驱动功放上电计划")


def _validate_identity_field_conflicts(mapping: RunResourceMapping, error: Any) -> None:
    """同一快照条目不得同时写 ``serial`` 与 ``full_code``。

    ``serial`` 只在历史读取边界被识别，读入后立即投影成 ``full_code``；新写出的快照只有
    ``full_code``。两条同时出现说明文档里存在两份互相独立的“完整设备码”，无法判断哪一份
    才是这台设备的身份，连接前的身份核验也就失去意义。只检查来源文档里真实出现的键，
    程序内直接构造的映射没有这条冲突。
    """
    instruments = mapping.raw.get("instruments") if mapping.raw else None
    if not isinstance(instruments, Mapping):
        return
    for name, entry in instruments.items():
        if name == POWER_SUPPLIES_KEY and isinstance(entry, Mapping):
            for supply_id, supply in entry.items():
                if isinstance(supply, Mapping):
                    _check_identity_fields(
                        supply, f"instruments.{POWER_SUPPLIES_KEY}.{supply_id}", error
                    )
            continue
        if isinstance(entry, Mapping):
            _check_identity_fields(entry, f"instruments.{name}", error)


def _check_identity_fields(entry: Mapping[str, Any], path: str, error: Any) -> None:
    if "serial" in entry and "full_code" in entry:
        error(
            path,
            "快照不能同时写 serial 与 full_code：完整设备码只有 full_code 一个字段",
        )


def _validate_power_supplies(mapping: RunResourceMapping, error: Any) -> None:
    """校验运行映射里的电源段。

    - 电源快照按计划路由生成：尚未确认上电顺序时集合为空是结构完整的可保存
      状态，运行就绪由规则 8 与 ``_validate_current_power_configuration`` 另行判定；
    - 新快照不得同时写旧单数条目，电源只有一个来源。判据是集合**键**在不在，不是
      集合非不非空——``power_supplies: {}`` 加旧条目同样是混写；
    - 旧快照的单数条目仍在时，按旧规则检查它自己的 ``model`` / ``visa_address``，
      缺字段报在旧键上，历史运行不会因为换了结构而“读得进、校验不过”；
    - 每条必须带身份：``label``、``model``、``full_code``、``device_key``、``visa_address``；
    - 集合键必须是该条目的 ``label``（它同时是 ``supply_id/CHx`` 的路由前缀）；
    - 地址不能与其它仪器或另一台电源重复，``device_key`` 不能重复——同一台设备
      在快照里出现两次只能意味着写错了身份。
    """
    supplies = mapping.power_supplies
    instruments = mapping.instruments
    seen_keys: Dict[str, str] = {}
    seen_addresses: Dict[str, str] = {}
    for name in ("signal_generator", "spectrum_analyzer"):
        instrument = instruments.get(name)
        if instrument is not None and isinstance(instrument.visa_address, str):
            seen_addresses.setdefault(instrument.visa_address.strip(), f"instruments.{name}")
    legacy = instruments.get(LEGACY_POWER_SUPPLY_KEY)
    legacy_entry = legacy if isinstance(legacy, InstrumentMapping) else None
    if legacy_entry is not None and mapping.declares_power_supplies():
        error(
            f"instruments.{LEGACY_POWER_SUPPLY_KEY}",
            "新运行映射只写 instruments.power_supplies，不能同时写旧的单数电源条目",
        )
    if legacy_entry is not None:
        _required_text(
            legacy_entry.model, f"instruments.{LEGACY_POWER_SUPPLY_KEY}.model", error
        )
        _required_text(
            legacy_entry.visa_address,
            f"instruments.{LEGACY_POWER_SUPPLY_KEY}.visa_address",
            error,
        )
    if not supplies:
        # 1.1 的运行映射只登记“计划里实际用到的电源”：尚未确认上电顺序时集合为空是
        # 结构完整、但还不能运行的状态（运行就绪由规则 8 与 `_validate_current_power_configuration`
        # 另行判定）。
        return
    for supply_id, supply in supplies.items():
        path = f"instruments.{POWER_SUPPLIES_KEY}.{supply_id}"
        if not _required_text(supply_id, path, error):
            continue
        if supply_id != supply.label:
            error(path, f"集合键必须是该电源的 label: {supply_id!r} != {supply.label!r}")
        for field in ("label", "model", "full_code", "device_key", "visa_address"):
            _required_text(getattr(supply, field), f"{path}.{field}", error)
        if isinstance(supply.device_key, str) and supply.device_key.strip():
            key = supply.device_key.strip()
            if key in seen_keys:
                error(
                    f"{path}.device_key",
                    f"同一设备不能登记为两台电源: {key}（另见 {seen_keys[key]}）",
                )
            else:
                seen_keys[key] = path
        if isinstance(supply.visa_address, str) and supply.visa_address.strip():
            address = supply.visa_address.strip()
            if address in seen_addresses:
                error(
                    f"{path}.visa_address",
                    f"多台仪器共用同一 VISA 地址: {address}（另见 {seen_addresses[address]}）",
                )
            else:
                seen_addresses[address] = path


# 便于调用方使用更短的通用名称。
validate_mapping = validate_run_mapping
