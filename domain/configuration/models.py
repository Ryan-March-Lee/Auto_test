"""测试方案和单次运行资源映射的数据模型与离线校验。

本模块只定义配置对象并执行输入校验，不负责 JSON 文件读取，也不创建 VISA 或其他硬件连接。

归属：domain。配置规则与值对象的唯一正式实现，
不依赖 Qt、VISA、文件格式与基础设施；正式配置文档只由 application 的配置编写服务生成。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple


# 配置文档（根 config.json、test_plan、run_mapping）的唯一版本来源。写入只写
# SUPPORTED_SCHEMA_VERSION；读取接受 READABLE_SCHEMA_VERSIONS（按旧→新排列）。
# 其它 ``schema_version`` 轴（运行快照包装、manifest、设备表、迁移摘要、结果文件）
# 各自定义，不引用这里的值。
SUPPORTED_SCHEMA_VERSION = "1.2"
READABLE_SCHEMA_VERSIONS = ("1.1", "1.2")
# 可以由 authoring 在用户明确保存时**重写**为当前版本的旧版本。这里必须显式列出，
# 不能从 READABLE_SCHEMA_VERSIONS 推导：将来新增的更高版本默认不可重写，否则
# ``authoring`` 会悄悄接受并降级比它更新的文档。1.0 是角色化电源段的只读历史形状，
# 不能重写，也不在这个集合里。
REWRITABLE_SCHEMA_VERSIONS = ("1.1",)
# 已停止支持的配置版本墓碑：只用于保存门禁与运行门禁的拒绝/提示，不参与读取、
# 升级或序列化；1.0 只能按当前模板重新创建。
RETIRED_SCHEMA_VERSIONS = ("1.0",)
SUPPORTED_COMPRESSION_POINTS = {"1dB", "3dB", "5dB"}
PLACEHOLDER_VALUES = {"", "无", "待填写", "<channel_name>", "<gate_or_drain_or_other>"}
# 起止功率的语义标记：``signal_source.start_power`` / ``stop_power`` / ``step``
# 表示**主功放（DUT）输入功率**，不再是信号源输出功率。该标记是必填项，缺少或写成
# 其它值都按配置错误拒绝，不根据历史数值猜测原功率范围。
# ``driver_mode.estimated_gain_db`` 是同一套语义的一部分：驱动功放预估增益，单位 dB，
# 单一全局值。
INPUT_POWER_REFERENCE = "dut_input"
SIGNAL_SOURCE_REFERENCE_FIELD = "power_reference"
DRIVER_GAIN_FIELD = "estimated_gain_db"
# 驱放最大输入功率（dBm）：有驱放链路中信号源输出设定值的硬上限。它是测试配置
# 参数，不是 DUT 输入目标；无驱放链路不读取。缺失表示旧配置尚未配置，读取保持
# 可打开，但保存/进入驱动测量前必须补齐。
DRIVER_MAX_INPUT_POWER_FIELD = "max_input_power"
# 功率扫描端点比较的相对容差。单段点位、合并点位与相邻计划连续性校验必须共用
# 同一个规则：浮点表述误差（1e-12 量级）既不能造出“空档/重叠”，也不能让终点消失。
POWER_SCAN_RELATIVE_TOLERANCE = 1e-12
# 1.2 计划条目的规范字段（顺序即写出顺序）与 1.1 的旧标量字段。配置校验、草稿读取
# 与 authoring 重写共用这两个集合，避免某一层漏掉字段而让同一份文档出现两个来源。
POWER_SCAN_PLAN_FIELDS = ("start_power", "step", "stop_power")
LEGACY_POWER_SCAN_FIELDS = ("start_power", "stop_power", "step")


def power_scan_boundary_tolerance(left: float, right: float) -> float:
    """两个功率端点“相等”的共享相对容差（dB）。

    只吸收浮点表述误差；用户真实填写的空档或重叠一定大于该容差。domain 与
    application 的纯计算入口共用本函数，避免配置校验和点位生成各写一份。
    """
    return max(abs(float(left)), abs(float(right)), 1.0) * POWER_SCAN_RELATIVE_TOLERANCE

# 缺少语义标记的文档不能再作为当前配置使用：直接当作 DUT 输入功率会改变实际驱动
# 电平，属于“根据历史数值猜测”。旧文件需要按当前模板重新创建。
POWER_REFERENCE_REQUIRED_MESSAGE = (
    "配置缺少功率范围语义：signal_source.power_reference 必须为 "
    f"{INPUT_POWER_REFERENCE!r}（主功放输入功率）；旧配置请按当前模板重新创建"
)
# 组内相邻两次通道开启之间的最大等待秒数（单位秒）。放在 domain 是因为它既是
# 编辑文档的字段范围（v1.1 §6.8），也要被 domain 的 ``validate_power_plan`` 使用；
# application 的 ``PowerPlan`` 值对象从本模块导入同一数值，全仓不出现第二份。
MAX_INTER_CHANNEL_DELAY_S = 60.0
# ``channel_settings`` 每条记录的完整字段集合（§6.1、§6.3）：路由两段平铺 + 工作值/
# 保护值 + 单位。1.1 不得写通道 ``role`` / ``connection`` 或其他旧字段；这里既是
# 写出前的形状判据，也用于拒绝任意未知字段。
CHANNEL_SETTING_FIELDS = frozenset(
    {
        "supply_id",
        "channel",
        "voltage",
        "current",
        "voltage_protection",
        "current_protection",
        "unit_voltage",
        "unit_current",
    }
)
# 旧运行快照里单数电源条目的键；新快照只写 ``instruments.power_supplies``。
LEGACY_POWER_SUPPLY_KEY = "power_supply"
# 运行映射里电源集合的键。电源只有一个来源：写它就不能再写旧单数条目。
POWER_SUPPLIES_KEY = "power_supplies"


@dataclass(frozen=True)
class PowerScanPlan:
    """一段 DUT 输入功率扫描计划：起始功率、步长、终止功率（1.2 正式形状）。

    一个 :class:`TestPlan` 至少包含一段；列表顺序就是执行顺序，不自动排序。
    这里只承载值，不判断相邻计划的衔接与 DUT 上限：那些判据由
    :func:`validate_test_plan`（配置边界）和 application 的纯计算入口统一实现，
    domain 不引入第二份点位算法。字段保持文档原名与原始 JSON 值，解析阶段不做
    宽松换算；非法值由校验报告到 ``signal_source.power_scan_plans[N]``。
    """

    start_power: Any = None
    step: Any = None
    stop_power: Any = None

    @classmethod
    def from_dict(cls, value: Any) -> "PowerScanPlan":
        """按文档键读取；非对象元素也保留为一个空计划，以便校验按索引报错。"""
        if not isinstance(value, Mapping):
            return cls()
        return cls(
            start_power=value.get("start_power"),
            step=value.get("step"),
            stop_power=value.get("stop_power"),
        )

    def to_dict(self) -> Dict[str, Any]:
        """写出规范键序 ``start_power`` / ``step`` / ``stop_power``。"""
        return {
            "start_power": self.start_power,
            "step": self.step,
            "stop_power": self.stop_power,
        }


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


@dataclass(frozen=True)
class RunConfiguration:
    test_plan: TestPlan
    run_mapping: RunResourceMapping


SETTLE_DELAY_KEY = "settle_delay_s"
MAX_SETTLE_DELAY_S = 60.0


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


def _route_document(value: Any) -> Any:
    """把一条路由收敛成 v1.1 的两段对象。

    正式模型允许调用方直接传入路由值对象（例如 application 的 ``SupplyChannel``），
    而 domain 不能反向依赖 application。``to_dict`` 必须只输出 JSON 原生类型，因此
    这里按 ``supply_id`` / ``channel`` 两个属性投影，不猜其它字段。未知形状原样返回，
    让正式校验报告问题。
    """
    if isinstance(value, Mapping):
        return {"supply_id": value.get("supply_id"), "channel": value.get("channel")}
    # application 的 ``DrainChannel`` 是“可选路由”包装：未配置时写 None，配置后
    # 解包到内层路由。domain 不导入该类型，只按属性形状识别。
    if hasattr(value, "route"):
        inner = value.route
        return None if inner is None else _route_document(inner)
    supply_id = getattr(value, "supply_id", None)
    channel = getattr(value, "channel", None)
    if isinstance(supply_id, str) and isinstance(channel, str):
        return {"supply_id": supply_id, "channel": channel}
    return value


def _drain_document(value: Any) -> Any:
    """把漏极字段收敛成 JSON 原生形状：``None``、单条路由对象或路由对象列表。

    ``drain_channel`` 兼容两种文档形状：旧配置写单条路由，配置页多选漏极时写列表。
    值对象（例如 application 的 ``DrainChannel``）按 ``routes`` 展开；单元素列表仍
    写成单条对象，保持旧文档与黄金样例的原样形状。
    """
    if isinstance(value, (list, tuple)):
        documents = [_route_document(item) for item in value]
        return _single_or_list(documents)
    routes = getattr(value, "routes", None)
    if routes is not None and not isinstance(value, (str, bytes, Mapping)):
        documents = [_route_document(item) for item in routes]
        return _single_or_list(documents)
    return _route_document(value)


def _single_or_list(documents: list[Any]) -> Any:
    if not documents:
        return None
    return documents[0] if len(documents) == 1 else documents


def _plan_document(value: Any) -> Any:
    """把一组上电计划收敛成 v1.1 的 ``{power_sequence, inter_channel_delay_s}``。

    与 :func:`_route_document` 同理：值对象（例如 application 的 ``PowerPlan``）
    不能直接进入 ``to_dict``，否则运行快照无法 JSON 序列化。顺序保持不变。
    """
    if isinstance(value, Mapping):
        sequence = value.get("power_sequence")
        return {
            "power_sequence": (
                [_route_document(item) for item in sequence]
                if isinstance(sequence, (list, tuple))
                else sequence
            ),
            "inter_channel_delay_s": value.get("inter_channel_delay_s"),
        }
    sequence = getattr(value, "power_sequence", None)
    if sequence is not None:
        return {
            "power_sequence": [_route_document(item) for item in sequence],
            "inter_channel_delay_s": getattr(value, "inter_channel_delay_s", None),
        }
    return value


def _list_value(value: Any) -> List[Any]:
    return list(value) if isinstance(value, list) else []


def _mapping_value(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _power_supply_mappings(value: Any) -> Dict[str, PowerSupplyMapping]:
    """读取 ``instruments.power_supplies``；非映射或空值时是空集合。"""
    if not isinstance(value, Mapping):
        return {}
    return {
        str(supply_id): PowerSupplyMapping.from_dict(item)
        for supply_id, item in value.items()
    }


def _scan_plans(value: Any) -> Tuple[PowerScanPlan, ...]:
    """把 ``signal_source.power_scan_plans`` 读成有序值对象；非列表按空集合。

    元素保持原始 JSON 值，解析阶段不抛异常：结构/数值问题由
    :func:`domain.configuration.validation_plan._validate_power_scan_plans` 按索引报告，读取本身不会因为一份坏配置失败。
    """
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(PowerScanPlan.from_dict(item) for item in value)
