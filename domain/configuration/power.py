"""配置功率扫描、电源与驱动参数的领域常量及值对象。

归属：domain。只依赖标准库，不依赖 mapping/plan 模块、基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping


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
SETTLE_DELAY_KEY = "settle_delay_s"
MAX_SETTLE_DELAY_S = 60.0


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
