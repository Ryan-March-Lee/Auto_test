"""设备侧仪器端口与测量契约的兼容再导出。

``InstrumentState``、低层信号源/频谱仪/电源端口和 ``InstrumentSession`` 是
设备基础设施契约，继续由 instrument 拥有。测量服务消费的端口、恢复端口、
能力常量与能力校验已下沉到
:mod:`application.ports.measurement_instrument`；本模块只短期再导出同一组
对象，迁移期入口在 PG-04 G1 删除。

状态模型边界（PG-04 F2）：``InstrumentState`` 是**物理资源与安全清理状态**的唯一
所有者，只描述一次仪器会话从创建到清理的资源事实，不写入 manifest，也不用于页面
的测量状态展示。持久化的运行与阶段事实由 ``domain.run.models`` 的 ``RunStatus`` /
``StageStatus`` 拥有，单次测量的控制生命周期由
``application.lifecycle.MeasurementLifecycle`` 拥有。三者语义不同，禁止合并成一个
枚举。

低层设备端口只描述业务所需的能力。所有数值单位写在方法名或参数注释中：
频率为 Hz，功率为 dBm，电压为 V，电流为 A，超时为秒。
适配器必须在前置条件不满足、超时或设备拒绝命令时抛出异常；端口不
规定自动重试，调用者应根据测量步骤决定是否重试。
"""

from __future__ import annotations

from enum import Enum
from typing import Iterable, Protocol, runtime_checkable

from application.ports.measurement_instrument import (
    DRIVER_POWER_CAPABILITIES,
    DUT_POWER_CAPABILITIES,
    SIGNAL_MEASUREMENT_CAPABILITIES,
    InstrumentCapabilityError,
    MeasurementInstrumentPort,
    PowerRecoveryPort,
    SpectrumRecoveryPort,
    require_measurement_capabilities,
)


__all__ = [
    "DRIVER_POWER_CAPABILITIES",
    "DUT_POWER_CAPABILITIES",
    "SIGNAL_MEASUREMENT_CAPABILITIES",
    "InstrumentCapabilityError",
    "InstrumentSession",
    "InstrumentState",
    "MeasurementInstrumentPort",
    "PowerRecoveryPort",
    "PowerSupplyPort",
    "SignalGeneratorPort",
    "SpectrumAnalyzerPort",
    "SpectrumRecoveryPort",
    "require_measurement_capabilities",
]


class InstrumentState(str, Enum):
    """单个仪器会话的物理资源状态与安全清理顺序。

    只描述一台仪器集合从创建到清理的资源事实（``created`` → ``validated`` →
    ``connected`` → ``prepared`` → ``powered`` / ``measuring`` → ``stopping`` →
    ``cleaned``）。它不描述持久化运行或阶段（``RunStatus`` / ``StageStatus``），
    也不描述一次测量的控制生命周期（``MeasurementLifecycle``）；关闭顺序由
    ``InstrumentSession`` 协议约束。
    """

    CREATED = "created"
    VALIDATED = "validated"
    CONNECTED = "connected"
    PREPARED = "prepared"
    POWERED = "powered"
    MEASURING = "measuring"
    STOPPING = "stopping"
    CLEANED = "cleaned"


@runtime_checkable
class SignalGeneratorPort(Protocol):
    """信号源端口；创建后 RF 必须保持关闭。"""

    rf_enabled: bool
    """当前 RF 输出状态；由 :meth:`set_rf_enabled` 维护。"""

    def connect(self, *, timeout_s: float = 10.0) -> None:
        """连接设备；失败抛出异常，不改变 RF 开关状态。"""

    def set_frequency_hz(self, frequency_hz: float, *, timeout_s: float = 5.0) -> None:
        """设置频率；要求已连接，frequency_hz 必须为正数。"""

    def set_power_dbm(self, power_dbm: float, *, timeout_s: float = 5.0) -> None:
        """设置功率；要求已连接且 RF 仍关闭，失败不得自动打开 RF。"""

    def set_rf_enabled(self, enabled: bool, *, timeout_s: float = 5.0) -> None:
        """切换 RF；开启前必须已连接且已完成准备，关闭操作应尽力执行。"""

    def close(self, *, timeout_s: float = 5.0) -> None:
        """关闭连接；实现应幂等，且关闭前尽力关闭 RF。"""


@runtime_checkable
class SpectrumAnalyzerPort(Protocol):
    """频谱仪端口。"""

    def connect(self, *, timeout_s: float = 10.0) -> None:
        """连接设备；超时或连接失败抛出异常。"""

    def set_center_frequency_hz(self, frequency_hz: float, *, timeout_s: float = 5.0) -> None:
        """设置中心频率；要求已连接，frequency_hz 必须为正数。"""

    def set_span_hz(self, span_hz: float, *, timeout_s: float = 5.0) -> None:
        """设置频率跨度；要求已连接，span_hz 必须为正数。"""

    def measure_peak_power_dbm(self, *, timeout_s: float = 10.0) -> float:
        """读取峰值功率；要求已连接并完成配置，读数失败抛出异常。"""

    def close(self, *, timeout_s: float = 5.0) -> None:
        """关闭连接；实现应幂等。"""


@runtime_checkable
class PowerSupplyPort(Protocol):
    """电源端口；本项目支持设备通道 ``CH1`` 和 ``CH2``。"""

    def connect(self, *, timeout_s: float = 10.0) -> None:
        """连接设备；失败抛出异常。"""

    def set_voltage(self, channel: str, voltage_v: float, *, timeout_s: float = 5.0) -> None:
        """设置通道电压；要求已连接且输出关闭。"""

    def set_voltage_v(self, channel: str, voltage_v: float, *, timeout_s: float = 5.0) -> None:
        """设置通道电压，单位 V；要求已连接且输出关闭。"""

    def set_current_limit(self, channel: str, current_a: float, *, timeout_s: float = 5.0) -> None:
        """设置通道电流保护；要求已连接，current_a 必须为非负数。"""

    def set_current_limit_a(self, channel: str, current_a: float, *, timeout_s: float = 5.0) -> None:
        """设置通道电流限值，单位 A；要求已连接。"""

    def set_voltage_protection_state(self, channel: str, enabled: bool, *, timeout_s: float = 5.0) -> None:
        """设置过压保护状态；不改变输出状态。"""

    def set_current_protection_state(self, channel: str, enabled: bool, *, timeout_s: float = 5.0) -> None:
        """设置过流保护状态；不改变输出状态。"""

    def set_voltage_protection(
        self,
        channel: str,
        voltage_protection_v: float,
        *,
        timeout_s: float = 5.0,
    ) -> None:
        """设置过压保护阈值，单位 V。"""

    def set_current_protection(
        self,
        channel: str,
        current_protection_a: float,
        *,
        timeout_s: float = 5.0,
    ) -> None:
        """设置过流保护阈值，单位 A。"""

    def set_output_enabled(self, channel: str, enabled: bool, *, timeout_s: float = 5.0) -> None:
        """切换输出；上电顺序由应用安全策略保证，关闭操作应幂等。"""

    def read_voltage(self, channel: str, *, timeout_s: float = 5.0) -> float:
        """读取通道电压，单位 V。"""

    def read_voltage_v(self, channel: str, *, timeout_s: float = 5.0) -> float:
        """读取通道电压，单位 V。"""

    def read_current(self, channel: str, *, timeout_s: float = 5.0) -> float:
        """读取通道电流，单位 A。"""

    def read_current_a(self, channel: str, *, timeout_s: float = 5.0) -> float:
        """读取通道电流，单位 A。"""

    def close(self, *, timeout_s: float = 5.0) -> None:
        """关闭连接；实现应幂等。"""


@runtime_checkable
class InstrumentSession(Protocol):
    """仪器集合的生命周期协议。

    实现必须按 ``created -> validated -> connected -> prepared`` 推进，
    测量期间可进入 ``powered``/``measuring``。成功阶段结束后必须能通过
    :meth:`end_stage` 回到 ``prepared`` 以复用同一端口；close 必须幂等，并尽力
    按 RF 关闭、供电关闭、连接关闭的顺序清理所有资源。
    """

    state: InstrumentState

    def validate(self, *, timeout_s: float = 10.0) -> None:
        """离线校验资源和端口；失败时不得连接、上电或打开 RF。"""

    def connect(self, *, timeout_s: float = 30.0) -> None:
        """连接全部端口；部分失败也必须允许后续 close 清理已连接资源。"""

    def prepare(self, *, timeout_s: float = 30.0) -> None:
        """配置端口但保持 RF 和电源输出关闭。"""

    def mark_powered(self, *, channels: Iterable[str] | None = None) -> None:
        """登记调用方已按显式通道计划打开（或可能打开）输出。

        不重新执行任何输出动作。``channels`` 是本次运行**可能已有输出**的物理
        通道 token（按上电顺序）；省略时退回会话构造时的通道序列。实现必须把它
        记录为后续 :meth:`end_stage` / ``close`` 的关断依据，而不是只改生命周期
        状态。
        """

    def end_stage(self, *, timeout_s: float = 30.0) -> None:
        """成功阶段结束后确认 RF/供电关闭并回到 ``prepared``，供下一阶段复用。

        任何关闭动作失败，或实现本身不具备关闭 RF/受管电源输出的能力而无法确认
        关闭，都必须阻止进入 ``prepared`` 并聚合上报；调用方据此关闭端口而不是复用
        未确认安全的会话。确认口径是关闭动作成功返回（不要求额外回读输出状态）。
        """

    def close(self, *, emergency: bool = False, timeout_s: float = 30.0) -> None:
        """执行幂等清理；emergency=True 时首先关闭 RF。"""
