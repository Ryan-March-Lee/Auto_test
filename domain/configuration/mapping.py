"""单次运行资源映射（``RunResourceMapping``）的数据模型与序列化。

归属：domain。只依赖标准库与同包版本/功率/序列化模块，
不依赖 plan/document、基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from domain.configuration.power import (
    LEGACY_POWER_SUPPLY_KEY,
    POWER_SUPPLIES_KEY,
)
from domain.configuration.serialization import _plan_document
from domain.configuration.versions import SUPPORTED_SCHEMA_VERSION


@dataclass(frozen=True)
class InstrumentMapping:
    """运行快照里的一台仪器（信号源、频谱仪或旧单数电源条目）。

    新快照冻结 ``label`` / ``model`` / ``full_code`` / ``device_key`` / ``visa_address``，
    运行期间不回查设备表；旧快照只有 ``model`` / ``visa_address``，读取时完整设备码仍从
    旧字段 ``serial`` 投影，写出时只保留已知字段，避免把历史形状改写成半新半旧。

    身份字段只能追加在既有的 ``model`` / ``visa_address`` 之后：按位置构造
    ``InstrumentMapping(model, visa_address)`` 的调用不能被静默改写成别的字段。
    """

    model: Optional[str] = None
    visa_address: Optional[str] = None
    label: Optional[str] = None
    full_code: Optional[str] = None
    device_key: Optional[str] = None

    @classmethod
    def from_dict(cls, value: Any) -> "InstrumentMapping":
        value = value if isinstance(value, Mapping) else {}
        # 历史读取边界：旧运行快照把完整设备码写在 ``serial`` 里。
        full_code = value.get("full_code")
        if full_code is None:
            full_code = value.get("serial")
        return cls(
            label=value.get("label"),
            model=value.get("model"),
            full_code=full_code,
            device_key=value.get("device_key"),
            visa_address=value.get("visa_address"),
        )

    def to_dict(self) -> Dict[str, Any]:
        fields = {
            "label": self.label,
            "model": self.model,
            "full_code": self.full_code,
            "device_key": self.device_key,
            "visa_address": self.visa_address,
        }
        return {key: value for key, value in fields.items() if value is not None}


@dataclass(frozen=True)
class PowerSupplyMapping:
    """运行快照里的一台本机供电电源，自带身份而不是只有名称。

    集合键（``RunResourceMapping.power_supplies``）是 ``supply_id``，即现场缩写设备码；
    ``device_key`` / ``full_code`` 用于追溯，``visa_address`` 用于连接。快照冻结后不再
    回查设备注册表，历史查看与重现都以这条记录为准。新快照只写 ``full_code``，不写任何
    旧字段名。
    """

    label: Optional[str] = None
    model: Optional[str] = None
    full_code: Optional[str] = None
    device_key: Optional[str] = None
    visa_address: Optional[str] = None

    @classmethod
    def from_dict(cls, value: Any) -> "PowerSupplyMapping":
        value = value if isinstance(value, Mapping) else {}
        # 历史读取边界：旧运行快照把完整设备码写在 ``serial`` 里。读入后立即投影为
        # ``full_code``；新文档不再写出旧键。
        full_code = value.get("full_code")
        if full_code is None:
            full_code = value.get("serial")
        return cls(
            label=value.get("label"),
            model=value.get("model"),
            full_code=full_code,
            device_key=value.get("device_key"),
            visa_address=value.get("visa_address"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "model": self.model,
            "full_code": self.full_code,
            "device_key": self.device_key,
            "visa_address": self.visa_address,
        }


@dataclass(frozen=True)
class ChannelMapping:
    channel: str
    role: Optional[str] = None
    connection: Optional[str] = None

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ChannelMapping":
        return cls(
            channel=value.get("channel", ""),
            role=value.get("role"),
            connection=value.get("connection"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"channel": self.channel, "role": self.role, "connection": self.connection}


@dataclass(frozen=True)
class RunResourceMapping:
    """本次测试现场实际使用的设备和通道映射。"""

    schema_version: str = SUPPORTED_SCHEMA_VERSION
    template: bool = False
    run_id: Optional[str] = None
    run_datetime: Optional[str] = None
    operator: Optional[str] = None
    instruments: Dict[str, InstrumentMapping] = field(default_factory=dict)
    power_supplies: Dict[str, PowerSupplyMapping] = field(default_factory=dict)
    # 来源文档是否显式写了 ``instruments.power_supplies``（哪怕集合是空的）。
    # 判断“写的是新结构还是旧结构”必须看这个键在不在，不能看集合是不是非空：
    # 否则 ``power_supplies: {}`` 加上旧单数条目会被当成纯旧快照悄悄放行，序列化
    # 时也会在两种结构之间来回变形状。它只描述文档形状，不参与相等比较。
    power_supplies_declared: bool = field(default=False, compare=False, repr=False)
    driver_enabled: bool = False
    # 1.1 计划的只读投影：由冻结的上电计划按顺序生成，消费方只读 ``channel``。
    # 1.0 原始键 ``dut_power_channels`` / ``driver_mode.power_channels`` 不再读取。
    driver_power_channels: List[ChannelMapping] = field(default_factory=list)
    dut_power_channels: List[ChannelMapping] = field(default_factory=list)
    # 1.1：冻结的上电计划（``{power_sequence, inter_channel_delay_s}``）。顺序只在
    # 编辑段可写，这里是创建运行时冻结的副本；形状由 validate_run_mapping 校验。
    dut_power_plan: Any = None
    driver_power_plan: Any = None
    notes: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RunResourceMapping":
        instruments = value.get("instruments", {})
        instruments = instruments if isinstance(instruments, Mapping) else {}
        power_supplies = instruments.get(POWER_SUPPLIES_KEY)
        driver = value.get("driver_mode", {})
        # 投影只来自 1.1 冻结计划：原始 1.0 角色化通道清单已停止读取。
        dut_legacy = _plan_channel_mappings(value.get("dut_power_plan"))
        driver_legacy = _plan_channel_mappings(
            driver.get("power_plan") if isinstance(driver, Mapping) else None
        )
        return cls(
            schema_version=value.get("schema_version", ""),
            template=value.get("template", False),
            run_id=value.get("run_id"),
            run_datetime=value.get("run_datetime"),
            operator=value.get("operator"),
            # 电源集合有自己的一层结构，不进 ``instruments`` 的逐台仪器表，否则
            # ``instruments`` 里会多出一条空仪器记录。
            instruments={
                name: InstrumentMapping.from_dict(item)
                for name, item in instruments.items()
                if name != POWER_SUPPLIES_KEY
            },
            power_supplies=_power_supply_mappings(power_supplies),
            power_supplies_declared=POWER_SUPPLIES_KEY in instruments,
            driver_enabled=driver.get("enabled", False) if isinstance(driver, Mapping) else False,
            driver_power_channels=driver_legacy,
            dut_power_channels=dut_legacy,
            dut_power_plan=value.get("dut_power_plan"),
            driver_power_plan=(
                driver.get("power_plan") if isinstance(driver, Mapping) else None
            ),
            notes=value.get("notes"),
            raw=dict(value),
        )

    def to_dict(self) -> Dict[str, Any]:
        """按当前结构写回电源段：集合与上电计划是唯一来源。

        新结构丢掉旧单数条目，只写 ``instruments.power_supplies``；上电顺序只写
        ``dut_power_plan`` / ``driver_mode.power_plan``，不再写出 1.0 的角色化通道。
        """
        instruments = {name: item.to_dict() for name, item in self.instruments.items()}
        if self.declares_power_supplies():
            # 电源只有一个来源：写集合时不再保留旧单数条目。
            instruments.pop(LEGACY_POWER_SUPPLY_KEY, None)
            instruments[POWER_SUPPLIES_KEY] = {
                supply_id: item.to_dict() for supply_id, item in self.power_supplies.items()
            }
        result: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "template": self.template,
            "run_id": self.run_id,
            "run_datetime": self.run_datetime,
            "operator": self.operator,
            "instruments": instruments,
            "driver_mode": {
                "enabled": self.driver_enabled,
                "power_plan": _plan_document(self.driver_power_plan),
            },
            "dut_power_plan": _plan_document(self.dut_power_plan),
        }
        result["notes"] = self.notes
        return result

    def declares_power_supplies(self) -> bool:
        """这份映射的电源段是否按新结构写。

        有集合条目，或来源文档显式写了集合键（即使集合是空的），都算新结构；程序里
        直接构造出 ``power_supplies={...}`` 的映射同样算。旧单数条目只有在“没有集合”
        时才是这个问题的唯一答案。
        """
        return bool(self.power_supplies) or self.power_supplies_declared


def _plan_channel_mappings(plan: Any) -> List["ChannelMapping"]:
    """从 1.1 上电计划投影出旧的 ``ChannelMapping`` 清单（只读兼容）。

    顺序就是冻结的上电顺序；``role`` / ``connection`` 已无业务含义，保持 ``None``。
    消费方应只读取 ``channel``（``supply_id/CHx``），步骤 7–9 结束后这份投影会删除。
    """
    if not isinstance(plan, Mapping):
        return []
    sequence = plan.get("power_sequence")
    if not isinstance(sequence, list):
        return []
    mappings: List[ChannelMapping] = []
    for item in sequence:
        if not isinstance(item, Mapping):
            continue
        supply_id = item.get("supply_id")
        channel = item.get("channel")
        if not isinstance(supply_id, str) or not isinstance(channel, str):
            continue
        mappings.append(ChannelMapping(channel=f"{supply_id}/{channel}"))
    return mappings


def _power_supply_mappings(value: Any) -> Dict[str, PowerSupplyMapping]:
    """读取 ``instruments.power_supplies``；非映射或空值时是空集合。"""
    if not isinstance(value, Mapping):
        return {}
    return {
        str(supply_id): PowerSupplyMapping.from_dict(item)
        for supply_id, item in value.items()
    }
