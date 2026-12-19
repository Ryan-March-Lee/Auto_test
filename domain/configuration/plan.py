"""测试方案（``TestPlan``）的数据模型与序列化。

归属：domain。只依赖标准库与同包版本/功率/序列化模块，
不依赖 mapping/document、基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from domain.configuration.power import (
    DRIVER_GAIN_FIELD,
    DRIVER_MAX_INPUT_POWER_FIELD,
    SIGNAL_SOURCE_REFERENCE_FIELD,
    PowerScanPlan,
)
from domain.configuration.serialization import (
    _drain_document,
    _list_value,
    _mapping_value,
)
from domain.configuration.versions import SUPPORTED_SCHEMA_VERSION


@dataclass(frozen=True)
class TestPlan:
    """稳定的测试方法和参数。

    功率扫描的正式来源（1.2 起）是 :attr:`power_scan_plans`：一段或多段
    :class:`PowerScanPlan`，列表顺序就是执行顺序。``start_power`` / ``stop_power`` /
    ``power_step`` 只是**单段兼容属性**：从 1.1 标量形状读取时合成一段计划、从单段
    计划反推，供尚未迁移到多段集合的调用方使用；多段计划下它们保持 ``None``，
    运行链路必须改用计划集合，不能把第一段当成全部。计划列表与旧标量同时提供
    （无论数值是否一致）都由 :func:`validate_test_plan` 拒绝，不选一个来源继续。

    正式语义仍是**主功放输入功率**范围与目标输入功率网格间隔，不是信号源输出功率。
    当前配置必须在 ``signal_source.power_reference`` 写入
    :data:`INPUT_POWER_REFERENCE`；缺少或写成其它值都是配置错误，不按历史数值猜测
    或换算。``driver_gain_estimate_db`` 是驱动功放的全局预估增益（dB），用于驱动映射
    的起点推算；驱动关闭时允许为空。``driver_max_input_power`` 是驱放最大输入功率
    （dBm），有驱放链路的信号源输出设定值不得超过它，驱动启用时必须填写。
    """

    schema_version: str = SUPPORTED_SCHEMA_VERSION
    template: bool = False
    plan_id: Optional[str] = None
    frequencies: List[Any] = field(default_factory=list)
    frequency_unit: str = "GHz"
    # 单段兼容属性：见类文档。新代码只读 ``power_scan_plans``。
    start_power: Optional[float] = None
    stop_power: Optional[float] = None
    power_step: Optional[float] = None
    # 1.2 正式功率扫描计划；顺序即执行顺序，至少一段。
    power_scan_plans: Tuple[PowerScanPlan, ...] = ()
    # 直接构造时“计划列表 + 旧标量”同时出现的标记（文档键名）。``None`` 表示尚未
    # 判定，由 __post_init__ 固定下来；dataclasses.replace() 会原样带回，避免把
    # 已由单段计划回填的兼容属性误判成两个来源。读取路径的同一冲突由 raw 检查报告。
    _conflicting_scan_scalars: Optional[Tuple[str, ...]] = field(
        default=None, compare=False, repr=False
    )
    power_unit: str = "dBm"
    power_reference: Optional[str] = None
    compression_point: Optional[str] = None
    attenuator_value: Optional[float] = None
    attenuator_unit: str = "dB"
    max_input_power: Optional[float] = None
    # 1.1：漏极测量路由与每路由工作值/保护值。保持文档形状（两段路由对象与
    # 平铺参数），由 :func:`validate_run_configuration` 做跨段判定；domain 不引入
    # 第二份路由/计划值对象，application 的 ``PowerPlan`` 只负责编辑段的值对象。
    drain_channel: Any = None
    channel_settings: List[Any] = field(default_factory=list)
    driver_enabled: bool = False
    # 驱动功放全局预估增益（dB）。驱动关闭时允许为空；是否必填由运行前置校验决定。
    driver_gain_estimate_db: Optional[float] = None
    # 驱放最大输入功率（dBm）。驱动开启时是信号源输出设定值的硬上限；旧配置缺失
    # 保持 None，读取不因此失败，但新的保存/驱动测量前必须补齐。
    driver_max_input_power: Optional[float] = None
    # 1.1：驱动功率路由的每路由工作值/保护值。1.0 的角色化结构不再读取或写出。
    driver_channel_settings: List[Any] = field(default_factory=list)
    other_parameters: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TestPlan":
        frequencies = value.get("frequencies", {})
        signal_source = value.get("signal_source", {})
        compression = value.get("compression_point", {})
        attenuator = value.get("attenuator", {})
        dut = value.get("dut", {})
        driver = value.get("driver_mode", {})
        return cls(
            schema_version=value.get("schema_version", ""),
            template=value.get("template", False),
            plan_id=value.get("plan_id"),
            frequencies=_list_value(frequencies.get("values", [])) if isinstance(frequencies, Mapping) else [],
            frequency_unit=frequencies.get("unit", "GHz") if isinstance(frequencies, Mapping) else "GHz",
            start_power=signal_source.get("start_power") if isinstance(signal_source, Mapping) else None,
            stop_power=signal_source.get("stop_power") if isinstance(signal_source, Mapping) else None,
            power_step=signal_source.get("step") if isinstance(signal_source, Mapping) else None,
            power_scan_plans=_scan_plans(
                signal_source.get("power_scan_plans")
                if isinstance(signal_source, Mapping)
                else None
            ),
            power_unit=signal_source.get("unit", "dBm") if isinstance(signal_source, Mapping) else "dBm",
            power_reference=(
                signal_source.get(SIGNAL_SOURCE_REFERENCE_FIELD)
                if isinstance(signal_source, Mapping)
                else None
            ),
            compression_point=compression.get("type") if isinstance(compression, Mapping) else None,
            attenuator_value=attenuator.get("value") if isinstance(attenuator, Mapping) else None,
            attenuator_unit=attenuator.get("unit", "dB") if isinstance(attenuator, Mapping) else "dB",
            max_input_power=dut.get("max_input_power") if isinstance(dut, Mapping) else None,
            drain_channel=dut.get("drain_channel") if isinstance(dut, Mapping) else None,
            channel_settings=_list_value(
                dut.get("channel_settings", []) if isinstance(dut, Mapping) else []
            ),
            driver_enabled=driver.get("enabled", False) if isinstance(driver, Mapping) else False,
            driver_gain_estimate_db=(
                driver.get(DRIVER_GAIN_FIELD) if isinstance(driver, Mapping) else None
            ),
            driver_max_input_power=(
                driver.get(DRIVER_MAX_INPUT_POWER_FIELD)
                if isinstance(driver, Mapping)
                else None
            ),
            driver_channel_settings=_list_value(
                driver.get("channel_settings", []) if isinstance(driver, Mapping) else []
            ),
            other_parameters=_mapping_value(value.get("other_parameters", {})),
            raw=dict(value),
        )

    def __post_init__(self) -> None:
        """把两套扫描表示收敛成一个来源，并补齐单段兼容属性。

        - 只给标量（旧调用方/测试）→ 合成一段计划，``to_dict`` 因此总能写出 1.2
          需要的列表；这不是“猜测”，只是把单段形状显式化。
        - 只给计划（1.2 文档）且只有一段 → 用该段回填兼容属性，单段消费方继续可用；
          多段时兼容属性保持 ``None``，避免把“第一段”误当成全部。
        - 计划列表与标量同时由调用方给出 → 记录冲突（:attr:`conflicting_scan_scalars`），
          由校验拒绝；这里不替调用方挑一个来源，也不把标量当派生值覆盖。
        """
        plans = self.power_scan_plans
        if not isinstance(plans, tuple):
            plans = tuple(plans) if isinstance(plans, (list, tuple)) else ()
        given_plans = bool(plans)
        if not plans and all(
            value is not None
            for value in (self.start_power, self.stop_power, self.power_step)
        ):
            plans = (
                PowerScanPlan(
                    start_power=self.start_power,
                    step=self.power_step,
                    stop_power=self.stop_power,
                ),
            )
        object.__setattr__(self, "power_scan_plans", plans)
        if self._conflicting_scan_scalars is None:
            object.__setattr__(
                self,
                "_conflicting_scan_scalars",
                (
                    tuple(
                        document_key
                        for attribute, document_key in (
                            ("start_power", "start_power"),
                            ("stop_power", "stop_power"),
                            ("power_step", "step"),
                        )
                        if getattr(self, attribute) is not None
                    )
                    if given_plans
                    else ()
                ),
            )
        if len(plans) == 1:
            single = plans[0]
            for name, value in (
                ("start_power", single.start_power),
                ("stop_power", single.stop_power),
                ("power_step", single.step),
            ):
                if getattr(self, name) is None:
                    object.__setattr__(self, name, value)

    @property
    def conflicting_scan_scalars(self) -> Tuple[str, ...]:
        """计划列表与旧标量同时显式提供时，被提供的标量键（文档键名）。

        正常读取的 1.1 标量与由单段计划回填的兼容属性都不算冲突。程序内直接构造
        的冲突在这里报告；从文档读取的冲突优先按 ``raw`` 检查报告，两者都不接受
        “一个来源读取、另一个来源继续运行”。
        """
        return self._conflicting_scan_scalars or ()

    def to_dict(self) -> Dict[str, Any]:
        """按版本写出正式测试方案。

        当前版本一律写 ``drain_channel`` / ``channel_settings``，绝不重新输出
        ``power_roles`` / ``power_channels``。功率扫描按版本区分：1.2 只写
        ``signal_source.power_scan_plans``，1.1 保持历史标量形状；同一份配置不会
        出现两个来源。
        """
        dut: Dict[str, Any] = {
            "max_input_power": self.max_input_power,
            "drain_channel": _drain_document(self.drain_channel),
            "channel_settings": [dict(item) if isinstance(item, Mapping) else item for item in self.channel_settings],
        }
        driver_mode: Dict[str, Any] = {
            "enabled": self.driver_enabled,
            "channel_settings": [
                dict(item) if isinstance(item, Mapping) else item
                for item in self.driver_channel_settings
            ],
        }
        if self.driver_gain_estimate_db is not None:
            driver_mode[DRIVER_GAIN_FIELD] = self.driver_gain_estimate_db
        # 驱放最大输入是当前版本参数；只在确实配置后写出，旧配置不会凭空多一个值。
        if self.driver_max_input_power is not None:
            driver_mode[DRIVER_MAX_INPUT_POWER_FIELD] = self.driver_max_input_power
        if self.schema_version == SUPPORTED_SCHEMA_VERSION:
            signal_source: Dict[str, Any] = {
                "power_scan_plans": [plan.to_dict() for plan in self.power_scan_plans],
                "unit": self.power_unit,
            }
        else:
            signal_source = {
                "start_power": self.start_power,
                "stop_power": self.stop_power,
                "step": self.power_step,
                "unit": self.power_unit,
            }
        if self.power_reference is not None:
            signal_source[SIGNAL_SOURCE_REFERENCE_FIELD] = self.power_reference
        return {
            "schema_version": self.schema_version,
            "template": self.template,
            "plan_id": self.plan_id,
            "frequencies": {"values": list(self.frequencies), "unit": self.frequency_unit},
            "signal_source": signal_source,
            "compression_point": {"type": self.compression_point},
            "attenuator": {"value": self.attenuator_value, "unit": self.attenuator_unit},
            "dut": dut,
            "driver_mode": driver_mode,
            "other_parameters": dict(self.other_parameters),
        }


def _scan_plans(value: Any) -> Tuple[PowerScanPlan, ...]:
    """把 ``signal_source.power_scan_plans`` 读成有序值对象；非列表按空集合。

    元素保持原始 JSON 值，解析阶段不抛异常：结构/数值问题由
    :func:`domain.configuration.validation_plan._validate_power_scan_plans` 按索引报告，读取本身不会因为一份坏配置失败。
    """
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(PowerScanPlan.from_dict(item) for item in value)
