"""组合配置文档（``test_plan`` + ``run_mapping``）与阶段专用入口的离线校验。

归属：domain。只依赖标准库与同包的类型/模型/校验模块，
不读写文件、不导入基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from domain.configuration.document import RunConfiguration
from domain.configuration.power import CHANNEL_SETTING_FIELDS
from domain.configuration.types import ConfigIssue, ConfigValidationResult
from domain.configuration.validation_common import (
    _finite_list,
    _is_finite_number,
    _number,
    _required_text,
    _validate_route_shape,
    _validate_version,
)
from domain.configuration.versions import (
    READABLE_SCHEMA_VERSIONS,
    RETIRED_SCHEMA_VERSIONS,
    REWRITABLE_SCHEMA_VERSIONS,
    SUPPORTED_SCHEMA_VERSION,
)
from domain.configuration.validation_mapping import (
    _validate_plan_document,
    validate_run_mapping,
)
from domain.configuration.validation_plan import (
    _validate_drain_routes,
    _validate_power_scan,
    validate_test_plan,
)


def validate_run_configuration(
    configuration: RunConfiguration, *, require_runnable: bool = True
) -> ConfigValidationResult:
    """校验一份运行配置。

    ``require_runnable=False`` 只做结构/类型校验，跳过“能不能真的开始一次运行”的
    v1.1 电源规则（§6.12 规则 8–13）。配置文件保存与迁移写盘用这个模式：迁移把用户
    尚未排序的计划写成空计划，这是可保存的合法状态（§6.6），真正的可运行判据在创建
    运行时再过一遍。默认仍为 ``True``，启动器、创建运行与继续运行的行为不变。
    """
    plan_result = validate_test_plan(configuration.test_plan)
    mapping_result = validate_run_mapping(configuration.run_mapping)
    errors = plan_result.errors + mapping_result.errors
    warnings = plan_result.warnings + mapping_result.warnings
    if require_runnable:
        errors.extend(_validate_current_power_configuration(configuration))
    return ConfigValidationResult(errors=errors, warnings=warnings)


def require_current_schema_version(
    configuration: RunConfiguration,
) -> List[ConfigIssue]:
    """创建/继续运行前的版本门禁：两段都必须等于当前写入版本。

    读取/查看/导出按 :data:`READABLE_SCHEMA_VERSIONS` 处理，1.0 与 1.1 的历史配置
    因此仍能打开；本判据只在“要基于它创建或继续运行”时使用（v1.1 §6.12 规则 16）。
    1.0 只读，不能升级或运行；:data:`REWRITABLE_SCHEMA_VERSIONS` 里的版本（当前只有
    1.1）可以在配置页核对后重新保存为当前版本；两者都不允许直接把旧配置送进硬件。
    """
    issues: List[ConfigIssue] = []
    for section, version in (
        ("test_plan.schema_version", configuration.test_plan.schema_version),
        ("run_mapping.schema_version", configuration.run_mapping.schema_version),
    ):
        if version == SUPPORTED_SCHEMA_VERSION:
            continue
        if version in RETIRED_SCHEMA_VERSIONS:
            instruction = (
                "1.0 只读，不能升级或运行；"
                f"请按当前模板重新创建配置（写入版本 {SUPPORTED_SCHEMA_VERSION}）"
            )
        elif version in REWRITABLE_SCHEMA_VERSIONS:
            instruction = (
                "请在配置页核对功率语义并重新保存为 "
                f"{SUPPORTED_SCHEMA_VERSION}（保存会显式升级配置）"
            )
        else:
            instruction = (
                "版本不受支持，请检查配置；当前可读取 "
                + "、".join(READABLE_SCHEMA_VERSIONS)
            )
        issues.append(
            ConfigIssue(
                "error",
                section,
                f"旧版配置不能创建或继续运行，{instruction}；当前为 {version!r}",
            )
        )
    return issues


def validate_cable_loss_configuration(configuration: RunConfiguration) -> ConfigValidationResult:
    """校验线损测量所需的最小配置。

    线损测量只使用信号源、频谱仪和衰减器，不应被
    功放测试的供电通道或驱动功放映射阻塞。完整功放运行仍使用
    ``validate_run_configuration``。

    本函数只定义线损阶段的最小契约；生产创建运行仍统一走完整运行校验
    （单一运行契约），因此这里不校验功率扫描计划不代表运行链路允许缺失计划。
    """
    errors: List[ConfigIssue] = []
    error = lambda path, message: errors.append(ConfigIssue("error", path, message))
    plan = configuration.test_plan
    mapping = configuration.run_mapping

    _validate_version(plan.schema_version, "schema_version", error)
    _finite_list(plan.frequencies, "frequencies.values", error, positive=True)
    if not plan.frequencies:
        error("frequencies.values", "必须是非空列表")
    _number(plan.attenuator_value, "attenuator.value", error, non_negative=True)

    for name in ("signal_generator", "spectrum_analyzer"):
        instrument = mapping.instruments.get(name)
        if instrument is None:
            error(f"instruments.{name}", "缺少仪器配置")
            continue
        _required_text(instrument.visa_address, f"instruments.{name}.visa_address", error)

    return ConfigValidationResult(errors=errors, warnings=[])


def validate_driver_mapping_configuration(configuration: RunConfiguration) -> ConfigValidationResult:
    """校验驱动功放映射所需的最小配置。

    驱动映射只测量信号源到频谱仪之间的 RF 链路。驱动功放可能由
    自带电源供电，因此不能把 DUT 供电通道或驱动功放电源分配作为本
    测量的必填项；驱动功放计划为空即表示自带供电，本系统不控制其电源。

    功率扫描是本阶段的最小必需项：目标网格由计划与 DUT 最大输入共同生成，
    所以计划本身（连续性、步长）和上限字段必须在这里就可判定，不能等到
    服务构造或长扫到一半才失败。线损阶段不使用目标网格，不做这项要求。

    本函数只定义驱动映射阶段的最小契约；生产创建运行在冻结快照前还会执行
    :func:`validate_run_configuration` 的完整校验。
    """
    errors: List[ConfigIssue] = []
    error = lambda path, message: errors.append(ConfigIssue("error", path, message))
    plan = configuration.test_plan
    mapping = configuration.run_mapping

    _validate_version(plan.schema_version, "schema_version", error)
    _finite_list(plan.frequencies, "frequencies.values", error, positive=True)
    if not plan.frequencies:
        error("frequencies.values", "必须是非空列表")
    _validate_power_scan(plan, error)
    # 目标网格把最后一段终点与该上限取较小值；上限非数值时不能静默跳过越限判据。
    _number(plan.max_input_power, "dut.max_input_power", error)
    _number(plan.attenuator_value, "attenuator.value", error, non_negative=True)

    for name in ("signal_generator", "spectrum_analyzer"):
        instrument = mapping.instruments.get(name)
        if instrument is None:
            error(f"instruments.{name}", "缺少仪器配置")
            continue
        _required_text(instrument.visa_address, f"instruments.{name}.visa_address", error)

    # 驱放上电计划只校验形状：空序列表示驱放自带供电，不要求本机上电顺序。
    _validate_plan_document(
        mapping.driver_power_plan, "run_mapping.driver_mode.power_plan", error
    )

    return ConfigValidationResult(errors=errors, warnings=[])


def _settings_routes(
    values: List[Any], path: str, error: Any
) -> Dict[tuple[str, str], Dict[str, Any]]:
    """把 ``channel_settings`` 读成路由表；重复与非法项已由形状校验报告。"""
    routes: Dict[tuple[str, str], Dict[str, Any]] = {}
    for index, item in enumerate(values):
        if not isinstance(item, Mapping):
            continue
        route = _validate_route_shape(
            item, f"{path}[{index}]", error, allowed_extra=CHANNEL_SETTING_FIELDS
        )
        if route is None:
            continue
        routes.setdefault(route, dict(item))
    return routes


def _validate_current_power_configuration(
    configuration: RunConfiguration,
) -> List[ConfigIssue]:
    """当前版本完整运行的电源/漏极与驱放安全规则。"""
    errors: List[ConfigIssue] = []

    def error(path: str, message: str) -> None:
        errors.append(ConfigIssue("error", path, message))

    plan = configuration.test_plan
    mapping = configuration.run_mapping
    # 形状错误已由 validate_run_mapping 报告；这里只取序列，不重复报形状问题。
    sequence = _validate_plan_document(
        mapping.dut_power_plan, "run_mapping.dut_power_plan", lambda _path, _message: None
    )
    settings: Dict[tuple[str, str], Dict[str, Any]] = {}
    for index, item in enumerate(plan.channel_settings):
        if not isinstance(item, Mapping):
            continue
        # 形状与字段白名单已由 validate_test_plan 报告；这里只取路由，不重复报错。
        route = _validate_route_shape(
            item,
            f"test_plan.dut.channel_settings[{index}]",
            lambda _path, _message: None,
            allowed_extra=CHANNEL_SETTING_FIELDS,
        )
        if route is None:
            continue
        settings.setdefault(route, {**item, "_index": index})

    # 规则 8：主功放的 DUT 上电顺序不能为空。
    if sequence is not None and not sequence:
        error(
            "run_mapping.dut_power_plan.power_sequence",
            "主功放运行必须配置非空的 DUT 上电顺序",
        )

    # 运行就绪还要求运行映射至少登记一台本机电源：1.1 的快照按计划路由生成，
    # 保存/迁移阶段允许为空，创建运行前必须已有实际使用的电源。
    if not mapping.power_supplies:
        error(
            "run_mapping.instruments.power_supplies",
            "必须至少登记一台本机供电电源",
        )

    # 规则 9：channel_settings 的路由集合必须等于序列路由集合。
    if sequence is not None and set(sequence) != set(settings):
        error(
            "test_plan.dut.channel_settings",
            "每个上电通道必须恰有一条通道参数，且不能有未上电的参数",
        )

    # 规则 10：序列里的每个路由都必须有可读的工作电压/电流。
    if sequence is not None:
        for route in sequence:
            item = settings.get(route)
            if item is None:
                continue
            index = item.get("_index", 0)
            for field in ("voltage", "current"):
                value = item.get(field)
                if not _is_finite_number(value):
                    error(
                        f"test_plan.dut.channel_settings[{index}].{field}",
                        "上电通道必须提供可读的工作值",
                    )

    # 规则 11/12：主功放必须至少有一个有效漏极，且全部在序列与通道参数里。
    # 文档形状既可以是单条两段路由，也可以是路由列表（配置页多选时写出列表）：
    # 多漏极各自读取电压/电流，效率按它们之和计算。
    drain_path = "test_plan.dut.drain_channel"
    drains = _validate_drain_routes(plan.drain_channel, drain_path, error)
    if not drains:
        error(
            drain_path,
            "主功放运行必须指定至少一个漏极通道（仅用于效率计算，不影响上电顺序）",
        )
    for drain, drain_item_path in drains:
        if sequence is not None and drain not in set(sequence):
            error(drain_item_path, "漏极通道必须包含在 DUT 上电顺序中")
        if drain not in settings:
            error(drain_item_path, "漏极通道必须提供通道参数（电压/电流）")
        # 规则 13：漏极电源必须已在快照中登记，且地址非空。
        supply = mapping.power_supplies.get(drain[0])
        if supply is None:
            error(
                f"run_mapping.instruments.power_supplies.{drain[0]}",
                "漏极通道引用的电源没有登记在运行映射中",
            )
        # 地址非空由 `_validate_power_supplies` 对每条已登记电源统一判定（同一路径），
        # 不在这里重复报告。
    return errors
