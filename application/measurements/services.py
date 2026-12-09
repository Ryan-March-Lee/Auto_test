"""Qt-independent measurement services used by the application use cases.

These services hold the measurement orchestration that historically lived in a
root-level module. That root module has been retired in refactor step 16, so
these symbols are only importable here. Their device dependency is the explicit
:class:`application.ports.measurement_instrument.MeasurementInstrumentPort` protocol; the VISA adapters
stay decoupled and UI code only translates events.

设备能力边界：三个服务在构造阶段按各自实际使用的方法校验
``MeasurementInstrumentPort`` 能力（信号通路、驱动电源、DUT 电源），能力不足时
立刻抛 :class:`application.ports.measurement_instrument.InstrumentCapabilityError`，不接受未声明的动态
设备对象，也不会在测量途中才发现缺失方法。

安全清理边界：服务只保存注入的测量会话协议
(:class:`application.ports.measurement_session.MeasurementSessionPort`)，由组装层
把具体设备安全流程适配成 ``SafetyCleanupPort``。application 不导入
``instrument.flow`` 的具体实现；每次清理都会产生结构化 ``CleanupRecord``，
清理失败时以 ``SafetyCleanupError`` 携带记录抛出，作为明确的运行终态。

单位边界：服务只把配置与输入文档当作**字符串/JSON 边界**，在构造或每次扫描前
转换成 :mod:`domain.measurement.values` 的值对象（``Frequency`` / ``Decibels`` /
``PowerDbm`` / ``PowerWatt`` / ``Percent``），计算完成后只把数值写回结果文档，
不再向纯计算函数传递裸浮点数。
"""

from __future__ import annotations

import logging
import math
import sys
import time
from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4

from application.dto.measurement_events import (
    CheckpointEvent,
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
    RecoveryProgressEvent,
    StoppedEvent,
)
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.measurement_events import EventSink
from application.errors import (
    CleanupError, DeviceCapabilityError, FailureRecord, MeasurementError, PowerCommunicationError,
    ProtocolError, SpectrumAnalyzerCommunicationError,
)
from application.ports.cleanup_events import CleanupEventPort
from application.ports.measurement_session import (
    CleanupRecord,
    MeasurementSessionBinding,
    MeasurementSessionPort,
    SafetyCleanupError,
    SafetyCleanupPort,
)
from application.dto.amplifier_inputs import (
    AmplifierInputError,
    AmplifierMeasurementInputs,
    PowerScanSchedule,
    PowerSweep,
    SupplyChannel,
    target_input_power_grid,
)
from application.dto.measurement_results import DriverMappingInput
from application.measurements.cleanup import (
    extend_cleanup_failures,
    finish_action,
    finish_cleanup_with_events,
    finish_local_action,
)
from application.measurements.driver_target_grid import require_driver_target_grid
from application.measurements.timing import (
    DEFAULT_AMPLIFIER_SETTLE_DELAY_S,
    DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
    DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S,
    settle_delay_seconds,
)
from domain.measurement.calculations import (
    calculate_cable_losses,
    calculate_path1_cable_losses,
    calculate_compression_result,
    calculate_efficiency,
    calculate_gain,
    calculate_small_signal_gain,
    compensate_amplifier_output_power,
    compensate_driver_output_power,
)
from domain.measurement.values import (
    CableLossProfile,
    CableLossTable,
    Decibels,
    Frequency,
    Percent,
    PowerDbm,
    PowerWatt,
)
from application.ports.measurement_instrument import (
    DRIVER_POWER_CAPABILITIES,
    DUT_POWER_CAPABILITIES,
    SIGNAL_MEASUREMENT_CAPABILITIES,
    MeasurementInstrumentPort,
    PowerRecoveryPort,
    SpectrumRecoveryPort,
    require_measurement_capabilities,
)


logger = logging.getLogger("pa_auto_test." + __name__)

# 三个阶段共用的单音扫描跨度；测量端口以 MHz 接收。
DEFAULT_MEASUREMENT_SPAN_MHZ = 0.3

# 驱动映射扫描的收敛与安全边界。
#
# 起点公式：最低目标输入 - 驱动功放预估增益 - 安全余量。扫描在
# 该起点向上自适应推进；源功率无论起点推算结果如何都不得越过硬件可设范围。
DRIVER_MAPPING_SAFETY_MARGIN_DB = 10.0
DRIVER_MAPPING_HIT_TOLERANCE_DB = 0.2
DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET = 32
DRIVER_MAPPING_MIN_STEP_DB = 0.05
DRIVER_MAPPING_MAX_STEP_DB = 10.0
DRIVER_MAPPING_MIN_SLOPE = 0.05
# 信号源可设定的功率范围（dBm）。驱动映射用它约束搜索起点/终点，无驱动模式在
# 打开 RF 之前用同一范围预检“目标 DUT 输入 + 线①”反算出的源功率，两处不各写一份。
SIGNAL_SOURCE_POWER_MIN_DBM = -100.0
SIGNAL_SOURCE_POWER_MAX_DBM = 20.0
_SIGNAL_SOURCE_POWER_EPSILON_DB = 1e-9
DRIVER_MAPPING_SOURCE_MIN_DBM = SIGNAL_SOURCE_POWER_MIN_DBM
DRIVER_MAPPING_SOURCE_MAX_DBM = SIGNAL_SOURCE_POWER_MAX_DBM
_DRIVER_MAPPING_SOURCE_EPSILON_DB = _SIGNAL_SOURCE_POWER_EPSILON_DB

# 线损阶段的读数有效性边界（dB）。
#
# 线损阶段固定以 0 dBm 驱动无源链路：路径损耗只可能让读数下降。读数高于
# ``+CABLE_LOSS_GAIN_TOLERANCE_DB`` 说明链路里出现了增益（接线错误、仪器内部
# 前置放大等），低于 ``-CABLE_LOSS_MAX_LOSS_DB`` 说明根本没有信号（噪声地板，
# 现场实测 -85…-102 dBm）。两种情形都不再按“损耗”计算，直接报错。
CABLE_LOSS_GAIN_TOLERANCE_DB = 1.0
CABLE_LOSS_MAX_LOSS_DB = 80.0


class DriverMappingError(MeasurementError):
    """驱动映射扫描无法在源功率范围内为某个目标取得实测命中点。"""


@dataclass
class _DriverMappingProbe:
    """单个频点的一次实测：源功率、补偿后驱放输出与是否已分配给目标。

    原始点必须保留每一次测量，命中读数只标记 ``used``，不从曲线中删除；同一读数
    不能再次满足另一个目标。
    """

    source_power: PowerDbm
    raw_power: PowerDbm
    output_power: PowerDbm
    used: bool = False


class ResultRepository(Protocol):
    """可选的结果仓储注入。

    ``None`` 表示调用方负责持久化，服务只返回原始负载；提供该对象时，服务在
    构造阶段校验它可写入，并把保存动作固定在构造结果里。
    """

    def save(self, result: Any) -> Any:
        """Persist a service result and return the repository-specific value."""


class NullEventSink:
    def publish(self, event: Any) -> None:
        pass


def _publish(sink: EventSink | None, event: Any) -> None:
    if sink is not None:
        sink.publish(event)


def _require_source_power_in_range(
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
    lower = SIGNAL_SOURCE_POWER_MIN_DBM - _SIGNAL_SOURCE_POWER_EPSILON_DB
    upper = SIGNAL_SOURCE_POWER_MAX_DBM + _SIGNAL_SOURCE_POWER_EPSILON_DB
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


def _require_event_sink(sink: EventSink | None) -> EventSink | None:
    """校验可选事件输出；缺陷在构造时暴露，而不是测量途中。"""
    if sink is None:
        return None
    if not callable(getattr(sink, "publish", None)):
        raise TypeError("event_sink 必须提供 publish(event) 方法")
    return sink


_SYSTEM_SLEEP = time.sleep
_LEGACY_CANCELLATION_POLL_S = 0.1


def _require_sleep_fn(sleep: Callable[[float], None] | None) -> Callable[[float], None]:
    if sleep is None:
        return time.sleep
    if not callable(sleep):
        raise TypeError("sleep_fn 必须是可调用对象")
    return sleep


def _require_result_saver(
    repository: ResultRepository | Callable[[Any], Any] | None,
) -> Callable[[Any], Any] | None:
    """把显式注入的结果仓储解析为单一写入函数。"""
    if repository is None:
        return None
    save = getattr(repository, "save", None)
    if callable(save):
        return save
    if callable(repository):
        return repository
    raise TypeError("result_repository 必须提供 save(result) 方法或本身可调用")


def _loss_table(loss_data: Any) -> CableLossTable:
    """把线损输入文档（``{"cable_losses": {频率键: {...}}}``）解析为值对象表。

    解析发生在测量服务构造阶段：缺频率、未知线缆字段或非数值会在任何设备动作之前
    失败，不再等到扫描中途查表才暴露。
    """
    if not isinstance(loss_data, MappingABC):
        raise TypeError("线损输入必须是 Mapping")
    cable_losses = loss_data.get("cable_losses")
    if not isinstance(cable_losses, MappingABC):
        raise TypeError("线损输入缺少 cable_losses 子对象")
    return CableLossTable.from_mapping(cable_losses, source="线损输入")


def _mapping_config(config: Any) -> Mapping[str, Any]:
    """历史配置形状的服务（线损/驱动映射）仍以映射为输入契约。"""
    if not isinstance(config, MappingABC):
        raise TypeError("测量服务配置必须是 Mapping")
    return config


def _config_number(config: Mapping[str, Any], key: str, label: str) -> float:
    """读取驱动映射必需的有限数值配置；缺失/非数值在硬件动作前失败。"""
    value = config.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"驱动映射配置缺少有效的{label}: {key}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"驱动映射配置的{label}必须是有限数值: {key}={value!r}")
    return number


def _cable_loss_from_reading(raw: float, frequency: float) -> float:
    """把 0 dBm 激励下的频谱仪读数换算成该频点的路径损耗（dB）。

    线损阶段是**无源**拓扑，读数合法性由两条边界表达：

    - 低于 ``-CABLE_LOSS_MAX_LOSS_DB``：链路已经没有可确认的信号（噪声地板、
      RF 未真正打开、频谱仪停在上一条旧轨迹），不能当成一个巨大的损耗；
    - 高于 ``+CABLE_LOSS_GAIN_TOLERANCE_DB``：链路出现了增益，说明接线或仪器配置
      与无源假设不符。

    两种情况都抛 :class:`MeasurementError`，错误文本带上频点、原始读数与判据，
    现场据此检查接线或 RF 通路；不再用 ``abs(0 - value)`` 把任意读数伪装成损耗。
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise MeasurementError(f"线损读数必须是数值，收到 {type(raw).__name__}")
    value = float(raw)
    if not math.isfinite(value):
        raise MeasurementError(f"线损读数必须是有限数值，收到 {raw!r}")
    loss = 0.0 - value
    if loss > CABLE_LOSS_MAX_LOSS_DB:
        raise MeasurementError(
            f"{frequency:g} GHz 线损读数 {value:g} dBm 低于有效下限："
            f"路径损耗 {loss:g} dB 超过 {CABLE_LOSS_MAX_LOSS_DB:g} dB 上限；"
            "该频点没有可确认的信号（请检查信号源 RF 输出、频谱仪扫描状态与接线）"
        )
    if loss < -CABLE_LOSS_GAIN_TOLERANCE_DB:
        raise MeasurementError(
            f"{frequency:g} GHz 线损读数 {value:g} dBm 高于 0 dBm 激励："
            f"链路出现 {(-loss):g} dB 增益；线损阶段要求无源链路，"
            "请检查接线与频谱仪内部前置放大"
        )
    return loss


def _power_scan_schedule(config: Mapping[str, Any]) -> PowerScanSchedule:
    """把驱动映射配置的 ``signal_source.power_scan_plans`` 收敛为计划集合。

    驱动映射的目标网格与配置页预览、主功放正式输入共用
    :func:`target_input_power_grid`，因此这里只负责把内部映射配置逐段读成
    :class:`PowerSweep`，不另写点位算法。列表顺序就是执行顺序；空列表、非列表、
    非对象元素以及段内非数值都在构造阶段失败，不会带着猜测值打开仪器。

    正式运行配置由 :func:`application.measurements.driver_mapping._service_config`
    从 1.2 ``TestPlan.power_scan_plans`` 生成，不再写旧单段标量；这里只接受计划
    列表，避免“有列表却仍沿旧标量”的第二来源。
    """
    source = config.get("signal_source")
    if not isinstance(source, MappingABC):
        raise ValueError("驱动映射配置缺少 signal_source 功率扫描计划")
    plans = source.get("power_scan_plans")
    if not isinstance(plans, (list, tuple)):
        raise ValueError(
            "驱动映射配置缺少 signal_source.power_scan_plans 列表："
            "目标网格必须来自 DUT 功率扫描计划"
        )
    if not plans:
        raise ValueError(
            "驱动映射配置的 signal_source.power_scan_plans 至少要有一段计划"
        )
    sweeps: list[PowerSweep] = []
    for index, item in enumerate(plans):
        path = f"signal_source.power_scan_plans[{index}]"
        if not isinstance(item, MappingABC):
            raise ValueError(
                f"驱动映射配置的 {path} 必须是 "
                "{start_power, step, stop_power} 对象"
            )
        try:
            sweeps.append(
                PowerSweep(
                    start=PowerDbm(
                        _config_number(item, "start_power", f"{path} 起始功率")
                    ),
                    stop=PowerDbm(
                        _config_number(item, "stop_power", f"{path} 终止功率")
                    ),
                    step=Decibels(
                        _config_number(item, "step", f"{path} 步进")
                    ),
                )
            )
        except AmplifierInputError as error:
            # 单段参数关系错误本身不带计划下标；补上配置页使用的路径，硬件动作前
            # 的失败信息才能直接对应到具体计划行。
            raise ValueError(f"{path} {error}") from error
    return PowerScanSchedule(plans=tuple(sweeps))


class _Service:
    """测量服务基类。

    ``run_id`` 是必需的运行标识：技术债步骤 4 已删除旧入口的默认运行 ID 兜底，
    测量事件与结果登记都必须携带真实运行 ID，不再有隐式兜底。

    设备依赖是显式的 :class:`application.ports.measurement_instrument.MeasurementInstrumentPort`：构造
    阶段按 ``required_capabilities`` 校验能力，缺失时抛
    ``InstrumentCapabilityError``；服务不再通过 ``getattr`` 猜测缺失的可选属性。

    依赖边界：

    - 安全清理端口在 :class:`MeasurementSessionBinding` 构造时校验 ``cleanup()``；
    - 结果持久化由提交通路决定：正式用例负责写入运行目录/仓储，服务收到
      ``result_repository=None`` 时只返回原始负载；提供仓储时保存动作在构造阶段
      一次解析，测量中途不再猜测；
    - 运行 ID、配置、事件输出、睡眠函数、取消令牌和稳定延时都在构造阶段校验，
      无效依赖不会等到硬件动作之后才暴露。

    ``config`` 由各服务按自己的输入契约解释：线损/驱动映射仍是历史映射，主功放
    使用正式输入模型 :class:`AmplifierMeasurementInputs`（技术债步骤 8）。
    """

    measurement_type = "measurement"
    default_settle_delay_s: float

    def __init__(self, config: Any, instrument: MeasurementInstrumentPort, *, run_id: str,
                 safety_cleanup: SafetyCleanupPort,
                 event_sink: EventSink | None = None, cancellation_token: CancellationToken | None = None,
                 result_repository: ResultRepository | Callable[[Any], Any] | None = None,
                 sleep_fn: Callable[[float], None] | None = None,
                 settle_delay_s: float,
                 owns_measurement_port: bool = True,
                 cleanup_events: CleanupEventPort | None = None):
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("测量服务必须提供有效运行 ID")
        if isinstance(settle_delay_s, bool) or not isinstance(settle_delay_s, (int, float)):
            raise TypeError("settle_delay_s 必须是数值")
        self.settle_delay_s = settle_delay_seconds(
            settle_delay_s, default=self.default_settle_delay_s, stage=self.measurement_type
        )
        if cancellation_token is not None and not callable(
            getattr(cancellation_token, "raise_if_cancelled", None)
        ):
            raise TypeError("cancellation_token 必须提供 raise_if_cancelled() 方法")
        self.config = config
        self.run_id = run_id
        # 服务只依赖测量会话协议：设备端口与安全清理端口在同一生命周期边界内，
        # 具体设备 flow 由组装层适配，application 不感知。
        self.inst_ctrl: MeasurementInstrumentPort = require_measurement_capabilities(
            instrument,
            requirement=type(self).__name__,
            capabilities=self.required_capabilities(config),
        )
        self.session: MeasurementSessionPort = MeasurementSessionBinding(
            instrument=self.inst_ctrl, safety_cleanup=safety_cleanup
        )
        self.event_sink = _require_event_sink(event_sink)
        self.cleanup_events = cleanup_events
        # 一次阶段执行的最终清理与取消/失败终态共享身份；正常完成只保留清理事件。
        # 线损路径 2 等待期间继续复用同一服务，因此身份不能按每次 run() 调用重新生成。
        self.cleanup_operation_id = uuid4().hex
        self.cancellation_token = cancellation_token or CancellationToken()
        self.result_repository = result_repository
        self._save_result = _require_result_saver(result_repository)
        self.sleep_fn = _require_sleep_fn(sleep_fn)
        self.owns_measurement_port = owns_measurement_port
        self.last_cleanup_record: CleanupRecord | None = None
        self.last_cleanup_error: BaseException | None = None

    @classmethod
    def required_capabilities(cls, config: Any) -> tuple[str, ...]:
        """返回本服务实际使用的设备能力；子类按测量类型追加。"""
        return SIGNAL_MEASUREMENT_CAPABILITIES

    def _check_cancelled(self) -> None:
        self.cancellation_token.raise_if_cancelled()

    def _wait_or_cancel(self, seconds: float) -> None:
        """等待稳定，并在返回到采样前再次检查停止请求。"""
        self._check_cancelled()
        cancellable_wait = getattr(self.sleep_fn, "wait_cancellable", None)
        if isinstance(self.cancellation_token, CancellationToken) and callable(cancellable_wait):
            # 仿真/倍率等待保留自己的时钟，同时把休眠交给令牌的 Event，停止立即可唤醒。
            cancellable_wait(seconds, self.cancellation_token)
        elif self.sleep_fn is not _SYSTEM_SLEEP:
            # 兼容旧的一参数测试时钟：它必须及时返回，不能自己无限阻塞。
            self.sleep_fn(seconds)
        elif isinstance(self.cancellation_token, CancellationToken):
            self.cancellation_token.wait(seconds)
        else:
            # 兼容仅提供 raise_if_cancelled() 的旧注入令牌。
            deadline = time.monotonic() + seconds
            while (remaining := deadline - time.monotonic()) > 0:
                _SYSTEM_SLEEP(min(remaining, _LEGACY_CANCELLATION_POLL_S))
                self._check_cancelled()
        self._check_cancelled()

    def _message(self, message: str) -> None:
        _publish(self.event_sink, MessageEvent(self.run_id, message=message))

    def _progress(self, fraction: float, stage: str) -> None:
        _publish(self.event_sink, ProgressEvent(self.run_id, fraction=fraction, stage=stage))

    def _save(self, result: Any) -> Any:
        if self._save_result is None:
            return result
        return self._save_result(result)

    def _cleanup(self, power_cleanup: Callable[[], None] | None = None) -> CleanupRecord:
        """执行安全清理并保存结构化记录；失败记录同样保留在服务上。"""
        self.last_cleanup_record = None
        self.last_cleanup_error = None
        try:
            record = self.session.cleanup(
                power_cleanup=power_cleanup,
                release_resources=self.owns_measurement_port,
            )
        except SafetyCleanupError as error:
            self.last_cleanup_record = error.record
            self.last_cleanup_error = error
            raise
        except Exception as error:
            self.last_cleanup_error = error
            raise
        if not isinstance(record, CleanupRecord):
            error = TypeError("安全清理端口必须返回 CleanupRecord")
            self.last_cleanup_error = error
            raise error
        self.last_cleanup_record = record
        return record


class CableLossService(_Service):
    """Measure both cable paths and apply the single cable-loss calculation.

    线损读数的两个前提：

    - **时序**：先把频谱仪配置到本次频点，再打开信号源 RF。连续扫描模式下，中心
      频率/span 的写入会在仪器内部触发新一轮扫描；若 RF 已经打开而轨迹还在旧频点，
      marker 会先在旧轨迹上搜峰值，读到的是噪声地板而不是本次频点的信号。
    - **有效性**：源功率固定为 0 dBm、链路是无源拓扑，因此读数必须落在
      ``[-CABLE_LOSS_MAX_LOSS_DB, +CABLE_LOSS_GAIN_TOLERANCE_DB]`` dBm 内。超出
      该范围说明没有信号或不满足无源假设，直接报错，不再用 ``abs()`` 把任意读数
      伪装成一个正的“损耗”。

    RF 打开到读数之间的等待由 ``settle_delay_s`` 决定（默认 1 s，可由配置的
    ``other_parameters.settle_delay_s`` 覆盖）。
    """

    measurement_type = "cable_loss"

    #: 没有配置时每个频点在 RF 打开后、读数之前的稳定时间（秒）。配置里的
    #: ``other_parameters.settle_delay_s`` 会覆盖它；这里保留历史节奏（1 秒/点）。
    default_settle_delay_s = DEFAULT_CABLE_LOSS_SETTLE_DELAY_S

    def __init__(self, config: Mapping[str, Any], instrument: MeasurementInstrumentPort, **kwargs: Any):
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        super().__init__(_mapping_config(config), instrument, **kwargs)
        # 旧的直接调用只传频点，保留原四线算法。
        self._driver_enabled = self.config.get("driver_enabled", True)
        self._path1_losses: dict[float, float] = {}
        self._path2_losses: dict[float, float] = {}

    def measure_path_loss(self, frequency: float) -> float:
        self._check_cancelled()
        self.inst_ctrl.set_frequency(frequency)
        self.inst_ctrl.set_power(0)
        # 先配置频谱仪再开 RF：配置触发的重新扫描必须发生在信号到达之前。
        self.inst_ctrl.set_center_frequency(frequency)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        self.inst_ctrl.rf_output_on()
        try:
            self._wait_or_cancel(self.settle_delay_s)
            raw = self.inst_ctrl.measure_power_with_average()
            return _cable_loss_from_reading(raw, frequency)
        finally:
            # 最后一次读数期间到达的停止请求也必须先于局部清理失败成为主异常。
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                defer_successful_cancellation=True,
            )

    @property
    def path1_losses(self) -> dict[float, float]:
        """Return the path-1 measurements collected so far."""
        return dict(self._path1_losses)

    def _completed_profile(self, frequency: Frequency) -> CableLossProfile:
        return calculate_cable_losses(
            Decibels(self._path1_losses[frequency.ghz]),
            Decibels(self._path2_losses[frequency.ghz]),
            driver_enabled=self._driver_enabled,
        )

    def partial_payload(self) -> dict[str, Any]:
        """停止时返回已经完整测完两条路径的频点。

        线损只有在同一频点的路径 1 与路径 2 都完成后才有正式线缆损耗；停在
        路径 1 或路径 2 中途时，没有完整频点就返回空 ``cable_losses``。
        """
        frequencies = tuple(
            Frequency.from_ghz(value) for value in self.config["test_frequencies"]
        )
        losses = CableLossTable(
            {
                frequency: self._completed_profile(frequency)
                for frequency in frequencies
                if frequency.ghz in self._path1_losses
                and frequency.ghz in self._path2_losses
            }
        )
        return {
            "cable_losses": losses.to_document(),
        }

    def cleanup(self) -> CleanupRecord:
        """Expose the common safety cleanup boundary to application callers."""
        return self._cleanup()

    def run(self, *, path2_confirmed: bool = True) -> dict[str, Any]:
        frequencies = tuple(
            Frequency.from_ghz(value) for value in self.config["test_frequencies"]
        )
        path1: dict[float, float] = dict(self._path1_losses)
        path2: dict[float, float] = dict(self._path2_losses)
        waiting_for_path2 = False
        try:
            if not path1:
                _publish(self.event_sink, CheckpointEvent(self.run_id, checkpoint="path1", prompt="请连接路径1"))
                for index, frequency in enumerate(frequencies):
                    path1[frequency.ghz] = self.measure_path_loss(frequency.ghz)
                    self._path1_losses = dict(path1)
                    # 路径 1 只测得线①/线②，路径 2 的线缆不发占位 0。
                    profile = calculate_path1_cable_losses(
                        Decibels(path1[frequency.ghz]),
                    )
                    _publish(
                        self.event_sink,
                        RealtimeDataEvent(
                            self.run_id,
                            measurement=self.measurement_type,
                            data={
                                "frequency": frequency.ghz,
                                "path": 1,
                                "path1_loss": path1[frequency.ghz],
                                "cable_losses": profile.to_mapping(),
                            },
                        ),
                    )
                    self._progress((index + 1) / (2 * len(frequencies)), "path1")
            if not path2_confirmed:
                self._check_cancelled()
                _publish(self.event_sink, CheckpointEvent(self.run_id, checkpoint="path2", prompt="请连接路径2"))
                waiting_for_path2 = True
                return {"path1_losses": path1, "path2_losses": path2, "status": "waiting"}
            # 路径2的确认由GUI在第一次运行返回waiting后完成。
            # 继续运行时不能再次发布检查点，否则GUI会把同一个确认事件
            # 当成新的弹窗请求，而路径2测量已经开始执行。
            for index, frequency in enumerate(frequencies):
                path2[frequency.ghz] = self.measure_path_loss(frequency.ghz)
                self._path2_losses = dict(path2)
                profile = self._completed_profile(frequency)
                _publish(
                    self.event_sink,
                    RealtimeDataEvent(
                        self.run_id,
                        measurement=self.measurement_type,
                        data={
                            "frequency": frequency.ghz,
                            "path": 2,
                            "path1_loss": path1[frequency.ghz],
                            "path2_loss": path2[frequency.ghz],
                            "cable_losses": profile.to_mapping(),
                        },
                    ),
                )
                self._progress(0.5 + (index + 1) / (2 * len(frequencies)), "path2")
            self._check_cancelled()
            losses = CableLossTable({frequency: self._completed_profile(frequency) for frequency in frequencies})
            result = {"cable_losses": losses.to_document()}
            self._save(result)
            self._progress(1.0, "complete")
            return result
        finally:
            if not waiting_for_path2:
                finish_cleanup_with_events(
                    self._cleanup,
                    events=self.cleanup_events,
                    run_id=self.run_id,
                    stage=self.measurement_type,
                    operation_id=self.cleanup_operation_id,
                    reason="cable_cleanup",
                )


class DriverPowerMappingService(_Service):
    """自适应测量驱放曲线，为每个目标输入功率找到独立实测命中点。

    起点与推进规则：

    - 每个频点从 ``最低目标输入 - 预估增益 - 10 dB`` 起步（源功率始终限制在
      -100 dBm 与“驱放最大输入功率/信号源硬件上限”的较小值之间）；
    - 依据当前实测输出与目标的误差调整源功率，接近目标时步长自然收缩；
    - 已形成目标两侧区间后改用区间二分，不再按固定步长扫完整范围；
    - 每个目标要求一次独立实测输出落在 ±0.2 dB 内，已命中读数不会再次分配给
      另一个目标；目标间隔小于容差时仍会新测一个源功率；
    - 每个目标有固定测量上限；到界、无有效进展或达到上限仍未命中时直接失败，
      不返回可供正式测试使用的完整映射；
    - 停止请求在测量返回、命中分配和完整结果提交三个边界都会生效，被取消的频点
      不计入完整映射。

    结果包含两层：``raw_points`` 保留每一次实测（审计用），``target_mapping`` 按
    目标 DUT 输入功率给出正式测试消费的目标表。目标表的每一行都直接来自该目标的
    独立实测命中点，因此目标网格必定被完整覆盖，也不会出现外推；主键始终是目标
    DUT 输入功率，计划编号不会进入结果 schema。
    """

    measurement_type = "driver_power_mapping"
    default_settle_delay_s = DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S

    def __init__(self, config: Mapping[str, Any], instrument: MeasurementInstrumentPort,
                 loss_data: Mapping[str, Any], **kwargs: Any):
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        super().__init__(_mapping_config(config), instrument, **kwargs)
        # 输入文档在构造阶段收敛为值对象：缺失频率、未知字段或非数值在硬件动作前失败。
        # 服务只保留解析后的表，不再同时持有原始文档副本。
        self.loss_table = _loss_table(loss_data)
        self.attenuator_value = Decibels.parse(config["attenuator"]["type"])
        self.gain_estimate = Decibels(
            _config_number(config, "driver_gain_estimate_db", "驱动功放预估增益")
        )
        # 驱放最大输入是信号源输出设定值的硬上限：搜索起点、推进候选与初始占位
        # 功率都必须落在它以下。配置值高于信号源硬件上限时取硬件上限；低于最小
        # 可设功率时没有任何合法源功率，构造阶段直接失败。
        self.driver_max_input_power = PowerDbm(
            _config_number(config, "driver_max_input_power", "驱放最大输入功率")
        )
        if self.driver_max_input_power.dbm < DRIVER_MAPPING_SOURCE_MIN_DBM:
            raise ValueError(
                "驱放最大输入功率不能低于信号源最小可设功率："
                f"{self.driver_max_input_power.dbm:g} dBm < "
                f"{DRIVER_MAPPING_SOURCE_MIN_DBM:g} dBm"
            )
        self.source_power_max_dbm = min(
            DRIVER_MAPPING_SOURCE_MAX_DBM, self.driver_max_input_power.dbm
        )
        # 目标网格与主功放正式测试共用同一个纯计算入口：扫描结束与 DUT 最大输入取
        # 较小值，非整步上限补入最后一点。
        self.target_powers = self._target_powers(config)
        # 每个完整频点的原始映射点；停止时只保存已经完整扫完的频点。
        self._mapping: dict[str, list[dict[str, float]]] = {}
        self._diagnostic_failure: dict[str, Any] | None = None

    @staticmethod
    def _target_powers(config: Mapping[str, Any]) -> tuple[PowerDbm, ...]:
        """配置计划 -> 全部频点共用的目标 DUT 输入功率网格。

        每个频点都复用构造期算出的同一份 ``target_powers``：段数、顺序、公共边界
        去重和 DUT 上限截断都只发生一次，不会因为频点不同而漂移。空档/重叠由共享
        入口拒绝，因此不会带着不完整的计划进入硬件动作。
        """
        schedule = _power_scan_schedule(config)
        limit = PowerDbm(
            _config_number(config, "max_dut_input_power", "DUT 最大输入功率")
        )
        return target_input_power_grid(schedule, limit)

    def partial_payload(self) -> dict[str, Any]:
        """返回已经完整扫完的驱动映射频点（原始实测点）。

        停止路径只保存审计数据，不生成目标表：只有完整覆盖全部目标点的映射才能
        作为正式输入，避免把“部分频点”伪装成可执行的目标网格。
        """
        return {
            "raw_points": {
                key: [dict(point) for point in points]
                for key, points in self._mapping.items()
            }
        }

    def diagnostic_failure_payload(self) -> dict[str, Any] | None:
        """返回最近一次驱动映射搜索失败的现场快照。"""
        if self._diagnostic_failure is None:
            return None
        return dict(self._diagnostic_failure)

    @classmethod
    def required_capabilities(cls, config: Mapping[str, Any]) -> tuple[str, ...]:
        return SIGNAL_MEASUREMENT_CAPABILITIES + DRIVER_POWER_CAPABILITIES

    def run(self) -> dict[str, Any]:
        mapping = self._mapping
        # 目标表只登记完整扫完的频点；键是目标 DUT 输入功率，不是源功率。
        target_mapping: dict[str, list[dict[str, float]]] = {}
        try:
            # 停止请求优先于任何设备动作：已经取消的运行不再给驱放上电。
            self._check_cancelled()
            self.inst_ctrl.setup_driver_amplifier_power()
            self.inst_ctrl.power_on_driver()
            frequencies = tuple(
                Frequency.from_ghz(value) for value in self.config["test_frequencies"]
            )
            for frequency_index, frequency in enumerate(frequencies):
                self._check_cancelled()
                raw_rows, target_rows = self._measure_frequency(
                    frequency,
                    frequency_index=frequency_index,
                    frequency_count=len(frequencies),
                )
                # 两个视图同进同退：一个频点只有完整覆盖全部目标后才会被登记，
                # 取消或失败不会留下“有原始点但没有目标表”的半成品。
                mapping[frequency.key] = raw_rows
                target_mapping[frequency.key] = target_rows
            # 提交完整结果前的最后一道门：最后一个频点完成后到达的停止请求不能被
            # 当成正常完成，映射不得进入正式测试输入。
            self._check_cancelled()
            result = {
                "raw_points": {
                    key: [dict(point) for point in points]
                    for key, points in mapping.items()
                },
                "target_mapping": {
                    key: [dict(point) for point in points]
                    for key, points in target_mapping.items()
                },
            }
            self._save(result)
            return result
        finally:
            finish_cleanup_with_events(
                lambda: self._cleanup(power_cleanup=self.inst_ctrl.power_off_driver),
                events=self.cleanup_events,
                run_id=self.run_id,
                stage="driver_mapping",
                operation_id=self.cleanup_operation_id,
                reason="driver_mapping_cleanup",
            )

    # -- 单频点扫描 --------------------------------------------------------

    def _measure_frequency(
        self,
        frequency: Frequency,
        *,
        frequency_index: int,
        frequency_count: int,
    ) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
        """扫描一个频点，返回（原始实测点, 目标表）。

        目标表与原始点来自同一次扫描：每个目标命中后立即把该命中点写成一行
        ``target_input_power_dbm / source_power_dbm / driver_output_power_dbm``。
        命中容差意味着实测输出不一定精确等于目标值，因此不能靠“从原始曲线反插值”
        生成目标表（曲线端点可能覆盖不到目标），直接采用实际命中点既保证覆盖全部
        目标，也保证源功率一定落在已实测范围内。
        """
        probes: list[_DriverMappingProbe] = []
        target_rows: list[dict[str, float]] = []
        # 初始占位功率同样不能越过驱放上限；RF 尚未打开，但保持所有下发值一致。
        self.inst_ctrl.set_power(min(-40.0, self.source_power_max_dbm))
        self.inst_ctrl.set_frequency(frequency.ghz)
        self.inst_ctrl.set_center_frequency(frequency.ghz)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        self.inst_ctrl.rf_output_on()
        try:
            self._measure_probe(
                frequency,
                self._initial_source_power(),
                probes,
                target_dbm=self.target_powers[0].dbm,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                completed_targets=0,
            )
            for target_index, target in enumerate(self.target_powers):
                self._check_cancelled()
                hit = self._find_unused_hit(probes, target.dbm)
                if hit is None:
                    hit = self._search_target(
                        frequency,
                        target.dbm,
                        probes,
                        frequency_index=frequency_index,
                        frequency_count=frequency_count,
                        completed_targets=target_index,
                    )
                # 分配命中是状态转移：读数返回后到达的停止请求不得让最后一个目标
                # 以“已完成”的身份进入结果。
                self._check_cancelled()
                hit.used = True
                target_rows.append(
                    {
                        "target_input_power_dbm": target.dbm,
                        "source_power_dbm": hit.source_power.dbm,
                        "driver_output_power_dbm": hit.output_power.dbm,
                    }
                )
                self._progress(
                    (
                        frequency_index
                        + (target_index + 1) / len(self.target_powers)
                    )
                    / frequency_count,
                    "scan",
                )
            return [
                {
                    "source_power_dbm": probe.source_power.dbm,
                    "driver_output_power_dbm": probe.output_power.dbm,
                    "gain_db": probe.output_power.dbm - probe.source_power.dbm,
                }
                for probe in probes
            ], target_rows
        finally:
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                defer_successful_cancellation=True,
            )

    def _initial_source_power(self) -> float:
        """最低目标输入 - 预估增益 - 安全余量，并收敛到硬件可设范围。"""
        value = (
            self.target_powers[0].dbm
            - self.gain_estimate.db
            - DRIVER_MAPPING_SAFETY_MARGIN_DB
        )
        return min(
            max(value, DRIVER_MAPPING_SOURCE_MIN_DBM),
            self.source_power_max_dbm,
        )

    def _measure_probe(
        self,
        frequency: Frequency,
        source_power: float,
        probes: list[_DriverMappingProbe],
        *,
        target_dbm: float,
        frequency_index: int,
        frequency_count: int,
        completed_targets: int,
    ) -> _DriverMappingProbe:
        self._check_cancelled()
        source = PowerDbm(source_power)
        self.inst_ctrl.set_power(source.dbm)
        self._wait_or_cancel(self.settle_delay_s)
        raw = self.inst_ctrl.measure_power_with_average()
        output = compensate_driver_output_power(
            PowerDbm(raw),
            frequency,
            self.loss_table,
            self.attenuator_value,
        )
        probe = _DriverMappingProbe(source, PowerDbm(raw), output)
        probes.append(probe)
        gain = output.dbm - source.dbm
        logger.info(
            "驱动映射探测 run_id=%s frequency_ghz=%.6g target_dbm=%.6f "
            "probe_index=%d source_set_dbm=%.6f analyzer_raw_dbm=%.6f "
            "driver_output_dbm=%.6f gain_db=%.6f",
            self.run_id,
            frequency.ghz,
            target_dbm,
            len(probes),
            source.dbm,
            raw,
            output.dbm,
            gain,
        )
        sweep_data = {
            "input_power_sg": [point.source_power.dbm for point in probes],
            "output_power_driver": [point.output_power.dbm for point in probes],
            "gain": [
                point.output_power.dbm - point.source_power.dbm for point in probes
            ],
        }
        _publish(
            self.event_sink,
            RealtimeDataEvent(
                self.run_id,
                measurement=self.measurement_type,
                data={
                    "frequency": frequency.ghz,
                    "target_dbm": target_dbm,
                    "probe_index": len(probes),
                    "analyzer_raw_power_dbm": raw,
                    "gain_db": gain,
                    "sweep_data": sweep_data,
                    "current_point": {
                        "input_power": source.dbm,
                        "output_power": output.dbm,
                    },
                },
            ),
        )
        self._progress(
            (
                frequency_index
                + completed_targets / len(self.target_powers)
            )
            / frequency_count,
            "scan",
        )
        # 读数已经产生，但停止请求在测量期间到达时必须在这里生效：命中判定与
        # 后续目标都不得越过取消边界，当前频点也不会被计入完整结果。
        self._check_cancelled()
        return probe

    def _search_target(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[_DriverMappingProbe],
        *,
        frequency_index: int,
        frequency_count: int,
        completed_targets: int,
    ) -> _DriverMappingProbe:
        attempts = 0
        tolerance = DRIVER_MAPPING_HIT_TOLERANCE_DB + _DRIVER_MAPPING_SOURCE_EPSILON_DB
        while attempts < DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET:
            source = self._next_source(frequency, target_dbm, probes)
            probe = self._measure_probe(
                frequency,
                source,
                probes,
                target_dbm=target_dbm,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                completed_targets=completed_targets,
            )
            attempts += 1
            if abs(probe.output_power.dbm - target_dbm) <= tolerance:
                return probe
        lower, upper = self._bracket(probes, target_dbm)
        if lower is not None and upper is not None:
            interval = (
                f"目标已被源功率 [{lower.source_power.dbm}, "
                f"{upper.source_power.dbm}] dBm 包围"
            )
        else:
            interval = "目标仍未被实测输出包围"
        reason = (
            f"驱动映射 {frequency.key} GHz 在 "
            f"{DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET} 次测量内未为 "
            f"{target_dbm} dBm 目标找到 ±{DRIVER_MAPPING_HIT_TOLERANCE_DB} dB "
            f"命中点（{interval}）"
        )
        self._diagnostic_failure = self._build_diagnostic_failure(
            frequency, target_dbm, probes, [], reason
        )
        logger.error(
            "驱动映射搜索达到测量上限 run_id=%s frequency_ghz=%.6g "
            "target_dbm=%.6f probe_count=%d error=%s",
            self.run_id,
            frequency.ghz,
            target_dbm,
            len(probes),
            reason,
        )
        raise DriverMappingError(reason)

    def _next_source(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[_DriverMappingProbe],
    ) -> float:
        lower, upper = self._bracket(probes, target_dbm)
        candidates: list[float] = []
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
                    key=lambda point: abs(point.output_power.dbm - target_dbm),
                )
            error = target_dbm - reference.output_power.dbm
            step = abs(error) / self._slope_hint(probes)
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
                self.source_power_max_dbm,
            )
            if not self._is_measured(probes, bounded):
                return bounded
        # 测量噪声可能使“最接近目标”的上下点不变。此时中点和两个四分点
        # 即使都已测过，整个合法区间仍可能有未测功率；不能把候选重用误报成
        # “无有效进展”。在当前 bracket 的源功率跨度内，优先补测最大的未测间隔。
        if lower is not None and upper is not None:
            fallback = self._widest_unmeasured_bracket_gap(lower, upper, probes)
            if fallback is not None:
                logger.warning(
                    "驱动映射搜索候选点已测过，回退到未测区间 run_id=%s "
                    "frequency_ghz=%.6g target_dbm=%.6f fallback_source_dbm=%.6f "
                    "bracket_source_dbm=[%.6f, %.6f] probe_count=%d",
                    self.run_id,
                    frequency.ghz,
                    target_dbm,
                    fallback,
                    min(lower.source_power.dbm, upper.source_power.dbm),
                    max(lower.source_power.dbm, upper.source_power.dbm),
                    len(probes),
                )
                return fallback
        else:
            # 尚未形成输出 bracket 时，若局部模型连续给出已测过的源功率，
            # 从已测轨迹沿目标方向的前沿最多推进一个最大步长。仍受硬下限、
            # 驱放最大输入和源功率上限约束；到达边界才报告真正无进展。
            frontier = (
                max(point.source_power.dbm for point in probes)
                if direction > 0
                else min(point.source_power.dbm for point in probes)
            )
            boundary = (
                self.source_power_max_dbm
                if direction > 0
                else DRIVER_MAPPING_SOURCE_MIN_DBM
            )
            available = abs(boundary - frontier)
            if available > _DRIVER_MAPPING_SOURCE_EPSILON_DB:
                fallback = frontier + direction * min(
                    available, DRIVER_MAPPING_MAX_STEP_DB
                )
                if not self._is_measured(probes, fallback):
                    logger.warning(
                        "驱动映射搜索候选点已测过，沿目标方向推进 run_id=%s "
                        "frequency_ghz=%.6g target_dbm=%.6f fallback_source_dbm=%.6f "
                        "probe_count=%d",
                        self.run_id,
                        frequency.ghz,
                        target_dbm,
                        fallback,
                        len(probes),
                    )
                    return fallback
        reason = self._no_progress_reason(frequency, target_dbm, candidates)
        self._diagnostic_failure = self._build_diagnostic_failure(
            frequency, target_dbm, probes, candidates, reason
        )
        logger.error(
            "驱动映射搜索无进展 run_id=%s frequency_ghz=%.6g target_dbm=%.6f "
            "candidates_dbm=%s probe_count=%d error=%s",
            self.run_id,
            frequency.ghz,
            target_dbm,
            candidates,
            len(probes),
            reason,
        )
        raise DriverMappingError(reason)

    @staticmethod
    def _widest_unmeasured_bracket_gap(
        lower: _DriverMappingProbe,
        upper: _DriverMappingProbe,
        probes: list[_DriverMappingProbe],
    ) -> float | None:
        """返回目标输出 bracket 内最大的未测源功率间隔中点。"""
        left = min(lower.source_power.dbm, upper.source_power.dbm)
        right = max(lower.source_power.dbm, upper.source_power.dbm)
        points = sorted(
            {
                left,
                right,
                *(
                    point.source_power.dbm
                    for point in probes
                    if left < point.source_power.dbm < right
                ),
            }
        )
        widest_midpoint: float | None = None
        widest_gap = _DRIVER_MAPPING_SOURCE_EPSILON_DB
        for start, stop in zip(points, points[1:]):
            gap = stop - start
            if gap <= widest_gap:
                continue
            midpoint = (start + stop) / 2.0
            if DriverPowerMappingService._is_measured(probes, midpoint):
                continue
            widest_gap = gap
            widest_midpoint = midpoint
        return widest_midpoint

    def _build_diagnostic_failure(
        self,
        frequency: Frequency,
        target_dbm: float,
        probes: list[_DriverMappingProbe],
        candidates: list[float],
        reason: str,
    ) -> dict[str, Any]:
        return {
            "measurement_type": self.measurement_type,
            "run_id": self.run_id,
            "frequency_ghz": frequency.ghz,
            "target_dbm": target_dbm,
            "source_power_min_dbm": DRIVER_MAPPING_SOURCE_MIN_DBM,
            "source_power_max_dbm": self.source_power_max_dbm,
            "driver_gain_estimate_db": self.gain_estimate.db,
            "attenuator_db": self.attenuator_value.db,
            "candidate_source_powers_dbm": list(candidates),
            "probes": [
                {
                    "probe_index": index,
                    "source_set_dbm": point.source_power.dbm,
                    "analyzer_raw_dbm": point.raw_power.dbm,
                    "driver_output_dbm": point.output_power.dbm,
                    "gain_db": point.output_power.dbm - point.source_power.dbm,
                    "used": point.used,
                }
                for index, point in enumerate(probes, start=1)
            ],
            "error": reason,
        }

    def _no_progress_reason(
        self, frequency: Frequency, target_dbm: float, candidates: list[float]
    ) -> str:
        """区分“源功率到界”和一般无进展，两种失败都必须可诊断。"""
        boundary: str | None = None
        for candidate in candidates:
            if candidate <= (
                DRIVER_MAPPING_SOURCE_MIN_DBM + _DRIVER_MAPPING_SOURCE_EPSILON_DB
            ):
                boundary = f"下界 {DRIVER_MAPPING_SOURCE_MIN_DBM:g} dBm"
                break
            if candidate >= (
                self.source_power_max_dbm - _DRIVER_MAPPING_SOURCE_EPSILON_DB
            ):
                boundary = f"上界 {self.source_power_max_dbm:g} dBm"
                if self.source_power_max_dbm < DRIVER_MAPPING_SOURCE_MAX_DBM:
                    boundary += "（受驱放最大输入功率限制）"
                break
        if boundary is not None:
            return (
                f"驱动映射 {frequency.key} GHz 的 {target_dbm} dBm 目标在源功率"
                f"{boundary} 已无有效进展：目标超出可设源功率范围，"
                "未生成完整映射"
            )
        return (
            f"驱动映射 {frequency.key} GHz 无法在源功率 "
            f"[{DRIVER_MAPPING_SOURCE_MIN_DBM}, {self.source_power_max_dbm}] dBm "
            f"内为 {target_dbm} dBm 目标找到新的可测点（无有效进展）"
        )

    @staticmethod
    def _is_measured(probes: list[_DriverMappingProbe], source_power: float) -> bool:
        return any(
            abs(point.source_power.dbm - source_power)
            <= _DRIVER_MAPPING_SOURCE_EPSILON_DB
            for point in probes
        )

    @staticmethod
    def _bracket(
        probes: list[_DriverMappingProbe], target_dbm: float
    ) -> tuple[_DriverMappingProbe | None, _DriverMappingProbe | None]:
        lower: _DriverMappingProbe | None = None
        upper: _DriverMappingProbe | None = None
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

    def _slope_hint(self, probes: list[_DriverMappingProbe]) -> float:
        ordered = sorted(probes, key=lambda point: point.source_power.dbm)
        for left, right in reversed(list(zip(ordered, ordered[1:]))):
            delta_source = right.source_power.dbm - left.source_power.dbm
            if delta_source <= _DRIVER_MAPPING_SOURCE_EPSILON_DB:
                continue
            slope = (
                right.output_power.dbm - left.output_power.dbm
            ) / delta_source
            if slope > 0.0:
                return max(slope, DRIVER_MAPPING_MIN_SLOPE)
        return max(abs(self.gain_estimate.db), DRIVER_MAPPING_MIN_SLOPE)

    @staticmethod
    def _find_unused_hit(
        probes: list[_DriverMappingProbe], target_dbm: float
    ) -> _DriverMappingProbe | None:
        tolerance = DRIVER_MAPPING_HIT_TOLERANCE_DB + _DRIVER_MAPPING_SOURCE_EPSILON_DB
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
            key=lambda point: abs(point.output_power.dbm - target_dbm),
        )


class AmplifierMeasurementService(_Service):
    """Run the main amplifier sweep, including protection and compression logic.

    输入是技术债步骤 7 定义的正式模型 :class:`AmplifierMeasurementInputs`：服务不再
    读取历史配置字典，频率、扫描点、压缩目标、衰减器、DUT 输入限制、驱动模式与供电
    通道全部来自同一对象的类型化字段。

    效率计算只读用户指定的漏极路由（步骤 10）：每条漏极的电压 × 电流相加得到
    ``dc_power``（多漏极就是把多台漏极的直流功率求和），其余 DUT 通道仍逐通道采样
    并写入 ``voltages`` / ``currents``，但不计入效率。漏极不参与上电、间隔或关断，
    只是测量数据来源。
    """

    measurement_type = "amplifier_measurement"
    default_settle_delay_s = DEFAULT_AMPLIFIER_SETTLE_DELAY_S
    # 通信恢复由用户停止请求终止；退避避免故障期间高速扫描和占用 VISA 后端。
    _RECONNECT_RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0)
    _RECONNECT_MAX_RETRY_DELAY_S = 10.0

    def __init__(self, inputs: AmplifierMeasurementInputs, instrument: MeasurementInstrumentPort,
                 loss_data: Mapping[str, Any],
                 driver_input: DriverMappingInput | None = None,
                 *, configuration_snapshot: Mapping[str, Any] | None = None, **kwargs: Any):
        if not isinstance(inputs, AmplifierMeasurementInputs):
            raise TypeError(
                "AmplifierMeasurementService 输入必须是 AmplifierMeasurementInputs，"
                f"收到 {type(inputs).__name__}"
            )
        # 主功放测量需要效率，因此至少要有一条漏极。配置/运行校验（domain）已经在
        # 创建运行前拦截；这里再守一道，保证直接构造服务时也不会静默把 dc_power 算成
        # 0。漏极只用于读数，不会因此改变上电序列。
        if not inputs.drain_channel.is_configured:
            raise AmplifierInputError(
                "主功放测量必须指定至少一个漏极通道（drain_channel）："
                "效率计算读取这些物理通道的电压/电流并求和"
            )
        self.inputs = inputs
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        super().__init__(inputs, instrument, **kwargs)
        # 校准输入在构造阶段收敛为值对象，缺字段或错误单位不会等到扫描中途才暴露；
        # 服务只保留解析后的表，不再同时持有原始文档副本。
        self.loss_table = _loss_table(loss_data)
        # 驱动模式只消费目标网格（目标 DUT 输入 -> 源功率 + 插值驱放输出）；原始
        # 曲线留在驱动映射结果文档中供审计，不进入本服务。目标表必须与配置生成的
        # 目标 DUT 点逐点一致（4.4）：数量、顺序、频率和功率唯一性在构造阶段校验，
        # 缺点/重复点/旧单计划目标表都不会进入硬件动作。
        self._driver_targets = require_driver_target_grid(inputs, driver_input)
        self.attenuator_value = inputs.attenuator
        self.compression_value = inputs.compression_target
        self.configuration_snapshot = dict(configuration_snapshot or {})
        # 完整频点的结果；停止时只保存已经完整扫完的频点。
        self._results: dict[str, Any] = {}
        self.recovered_cleanup_failures: tuple[tuple[str, BaseException | str], ...] = ()
        self._power_recovery = instrument if isinstance(instrument, PowerRecoveryPort) else None
        self._spectrum_recovery = instrument if isinstance(instrument, SpectrumRecoveryPort) else None

    def partial_payload(self) -> dict[str, Any]:
        """返回已经完整扫完的主功放频点结果。"""
        return {
            "results": dict(self._results),
            "configuration_snapshot": dict(self.configuration_snapshot),
        }

    @classmethod
    def required_capabilities(cls, inputs: Any) -> tuple[str, ...]:
        """主功放扫描必用 DUT 电源能力；驱动模式开启时才要求驱动电源能力。

        输入契约与构造器一致：独立调用本方法（例如装配层查询能力）也必须传入正式
        输入模型，不能因为类型不符而静默少报驱动电源能力。
        """
        if not isinstance(inputs, AmplifierMeasurementInputs):
            raise TypeError(
                "AmplifierMeasurementService.required_capabilities 的输入必须是 "
                f"AmplifierMeasurementInputs，收到 {type(inputs).__name__}"
            )
        capabilities = SIGNAL_MEASUREMENT_CAPABILITIES + DUT_POWER_CAPABILITIES
        if inputs.driver_enabled:
            capabilities += DRIVER_POWER_CAPABILITIES
        return capabilities

    def _plan_scan_points(
        self, frequency: Frequency
    ) -> tuple[tuple[PowerDbm, PowerDbm, PowerDbm | None], ...]:
        """在触碰仪器之前确定整组扫描点。

        驱动模式只读取已完成的目标映射；无驱动模式把每个目标 DUT 输入按线①
        反算成源功率，并对整组点做范围预检。两种模式的计算或校验失败都发生在
        任何仪器动作之前，因此不会留下“扫到一半才发现目标表或源功率不可用”的
        半成品运行。

        返回 ``(目标 DUT 输入, 实际下发的源功率, 驱放输出或 None)``。无驱动模式
        的第三项恒为 ``None``，``input_power_dut`` 直接记录第一项，不再二次扣减线损。
        """
        if not self.inputs.driver_enabled:
            cable1 = self.loss_table.profile_at(frequency).dut_input_path_loss()
            reverse_calculated = tuple(
                (target, PowerDbm(target.dbm + cable1.db))
                for target in self.inputs.target_input_powers
            )
            checked = _require_source_power_in_range(frequency, reverse_calculated)
            return tuple((target, source, None) for target, source in checked)
        # 驱动模式直接消费构造阶段已校验的目标表；顺序、数量和功率在构造时已与
        # 配置生成的目标 DUT 点对齐，这里不再过滤、排序或自行补点。
        targets = self._driver_targets.get(frequency)
        if targets is None:
            raise AmplifierInputError(
                f"驱动映射目标表缺少测试频率 {frequency.key} 的目标点"
            )
        return tuple(
            (
                PowerDbm(point.target_input_power_dbm),
                PowerDbm(point.source_power_dbm),
                PowerDbm(point.driver_output_power_dbm),
            )
            for point in targets
        )

    def perform_power_sweep(
        self,
        frequency: float,
        *,
        frequency_index: int = 0,
        frequency_count: int = 1,
    ) -> dict[str, Any]:
        """扫描一个频点，并按**整次测量**发布进度。

        ``frequency_index`` / ``frequency_count`` 描述本频点在整次主功放测量里的
        位置：进度始终是 0～1 的整体比例，不在每个频点重新从 0 开始。只扫单个频点
        的调用方保留默认值，此时整体进度就等于本频点进度。

        压缩提前结束是正常完成：显式补发本频点结尾的整体进度，下个频点因此从正确
        的起点继续；DUT 输入保护触发时属于异常停止，不补发结尾进度。
        """
        if frequency_count < 1:
            raise ValueError("frequency_count 必须至少为 1")
        if not 0 <= frequency_index < frequency_count:
            raise ValueError(
                "frequency_index 必须落在 [0, frequency_count) 内"
            )
        compression_value = self.compression_value
        attenuator_value = self.attenuator_value
        frequency_value = Frequency.from_ghz(frequency)
        maximum = self.inputs.max_dut_input_power.dbm
        # 先解析/预检整组点，再执行任何仪器动作：目标表缺频点、线损缺失或源功率
        # 越界都必须在 set_power/set_frequency/rf_output_on 之前暴露。
        scan_points = self._plan_scan_points(frequency_value)
        # 驱动链路的初始化设定也受驱放输入上限约束；无驱动模式保持原来的 -40 dBm。
        initial_source_power = -40.0
        if self.inputs.driver_enabled:
            limit = self.inputs.driver_max_input_power
            # DTO 已保证驱动模式必填，保留防御式检查，避免未来绕开 DTO 时无界下发。
            if limit is None:
                raise AmplifierInputError("驱动模式缺少驱放最大输入功率")
            initial_source_power = min(initial_source_power, limit.dbm)
        self.inst_ctrl.set_power(initial_source_power)
        self.inst_ctrl.set_frequency(frequency)
        self.inst_ctrl.set_center_frequency(frequency)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        supplies = self.inputs.dut_supplies()
        # 效率只读用户指定的漏极路由（来自冻结的 test_plan.drain_channel）。多条
        # 漏极各自取电压 × 电流后相加；其它 DUT 通道照常逐通道采样并写入结果，但
        # 不参与 dc_power 求和。
        drain_routes = frozenset(self.inputs.drain_channel.routes)
        if not drain_routes:  # 构造阶段已拒绝；保留防御，避免静默算出 0 效率
            raise AmplifierInputError(
                "主功放测量必须指定至少一个漏极通道（drain_channel）："
                "效率计算读取这些物理通道的电压/电流并求和"
            )
        data = {"input_power_dut": [], "output_power_dut": [], "gain": [], "sg_power": [],
                "voltages": [], "currents": [], "dc_power": [], "efficiency": []}
        point_count = max(len(scan_points), 1)
        frequency_complete = True
        last_progress = 0.0
        baseline = None
        baseline_points = 3
        compression_type = f"{compression_value.db:g}dB"
        try:
            self._check_cancelled()
            self.inst_ctrl.rf_output_on()
            for index, (dut_target, sg_set, driver_output) in enumerate(scan_points):
                self._check_cancelled()
                # 无驱动模式记录的 DUT 输入就是目标点本身（不再二次扣减线损），
                # 源功率是反算后实际下发的设定值；驱动模式的源功率与 DUT 输入
                # 都来自已完成的目标映射。
                sg_power = sg_set
                dut_input = driver_output if driver_output is not None else dut_target
                if dut_input.dbm > maximum:
                    self._message(
                        f"DUT 输入保护触发: {frequency} GHz, {dut_input.dbm:.2f} dBm > {maximum:.2f} dBm"
                    )
                    _publish(
                        self.event_sink,
                        StoppedEvent(self.run_id, reason="DUT 输入功率保护", emergency=True),
                    )
                    frequency_complete = False
                    break
                self.inst_ctrl.set_power(sg_power.dbm)
                self._wait_or_cancel(self.settle_delay_s)
                raw = self.inst_ctrl.measure_power_with_average()
                output = compensate_amplifier_output_power(
                    PowerDbm(raw),
                    frequency_value,
                    self.loss_table,
                    attenuator_value,
                )
                voltage, current = {}, {}
                drain_power: dict[SupplyChannel, float] = {}
                for supply_id, channels in supplies.items():
                    for channel in channels:
                        route = SupplyChannel(supply_id=supply_id, channel=channel)
                        measured_voltage = self.inst_ctrl.read_voltage(supply_id, channel)
                        measured_current = self.inst_ctrl.read_current(supply_id, channel)
                        # 结果键沿用历史 ``supply_id_channel`` 拼接格式（结果兼容）；
                        # 但物理路由选择只比较 SupplyChannel：路由两段都允许下划线，
                        # 不同路由可能拼出同一个键，绝不能用键反推漏极。
                        key = f"{supply_id}_{channel}"
                        voltage[key] = measured_voltage
                        current[key] = measured_current
                        if route in drain_routes:
                            drain_power[route] = measured_voltage * measured_current
                # dc_power 的语义是「全部漏极的直流功率之和」：其余通道只进结果列。
                missing = drain_routes.difference(drain_power)
                if missing:
                    tokens = "、".join(sorted(route.token for route in missing))
                    raise AmplifierInputError(
                        "漏极通道 {routes} 不在此次 DUT 采样通道中，无法计算效率".format(
                            routes=tokens
                        )
                    )
                dc_power = sum(drain_power.values())
                gain = calculate_gain(output, dut_input)
                efficiency = calculate_efficiency(output, PowerWatt(dc_power))
                data["sg_power"].append(sg_power.dbm)
                data["input_power_dut"].append(dut_input.dbm)
                data["output_power_dut"].append(output.dbm)
                data["gain"].append(gain.db)
                data["voltages"].append(voltage); data["currents"].append(current)
                data["dc_power"].append(dc_power); data["efficiency"].append(efficiency.percent)
                if len(data["gain"]) == baseline_points:
                    baseline = calculate_small_signal_gain(map(Decibels, data["gain"]), baseline_points)
                _publish(self.event_sink, RealtimeDataEvent(self.run_id, measurement=self.measurement_type,
                    data={"frequency": frequency, "sweep_data": {key: list(value) for key, value in data.items()},
                          "compression_type": compression_type,
                          "small_signal_gain_db": baseline.db if baseline is not None else None,
                          "current_point": {"sg_power": sg_power.dbm, "dut_input_power": dut_input.dbm,
                                            "output_power": output.dbm, "gain": gain.db,
                                            "efficiency": data["efficiency"][-1],
                                            "dc_power": dc_power}}))
                last_progress = (
                    frequency_index + (index + 1) / point_count
                ) / frequency_count
                self._progress(last_progress, "scan")
                if baseline is not None and index >= baseline_points and (baseline - gain).db >= compression_value.db:
                    break
            # 压缩提前结束也代表本频点完成：补发结尾进度，避免进度停在中途、
            # 下个频点又从本频点起点倒退。正常扫完整组点时结尾已发布过，不重复。
            if frequency_complete:
                boundary = (frequency_index + 1) / frequency_count
                if last_progress < boundary:
                    self._progress(boundary, "scan")
        finally:
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                label="扫频后的 RF 关闭",
                defer_successful_cancellation=True,
            )
        result = calculate_compression_result(
            [Decibels(value) for value in data["gain"]],
            [PowerDbm(value) for value in data["input_power_dut"]],
            [PowerDbm(value) for value in data["output_power_dut"]],
            [Percent(value) for value in data["efficiency"]],
            [PowerDbm(value) for value in data["sg_power"]],
            compression_value,
            small_gain_points=baseline_points,
        )
        return {"compression_type": compression_type,
                "compression_point": result.compression_point.to_mapping(),
                "small_signal_gain": result.small_signal_gain.db, "sweep_data": data,
                "compression_achieved": result.compression_achieved}

    def _recovery_event(
        self, supply_id, phase, message, done=0, total=0, *, device_kind="power_supply", attempt=0,
    ) -> None:
        _publish(self.event_sink, RecoveryProgressEvent(
            self.run_id, phase=phase, supply_id=supply_id, message=message,
            done=done, total=total, device_kind=device_kind, attempt=attempt,
        ))

    def _recover_supply(self, error, *, verify_bias: bool) -> None:
        port = self._power_recovery
        assert port is not None
        supply_id = error.supply_id
        logger.warning("主功放电源通信故障 run_id=%s: %s", self.run_id, error, exc_info=error)
        self._recovery_event(supply_id, "reconnecting", "正在确认射频已关闭")
        self.inst_ctrl.rf_output_off()
        port.confirm_rf_off()
        port.recover_power_supply(
            supply_id,
            report=lambda phase, message, done=0, total=0: self._recovery_event(
                supply_id, phase, message, done, total
            ),
            check_cancelled=self._check_cancelled if verify_bias else lambda: None,
            verify_bias=verify_bias,
        )

    def _reconnect_retry_delay(self, attempt: int) -> float:
        if attempt > len(self._RECONNECT_RETRY_DELAYS_S):
            return self._RECONNECT_MAX_RETRY_DELAY_S
        return self._RECONNECT_RETRY_DELAYS_S[attempt - 1]

    def _wait_for_reconnect_retry(self, attempt: int, recovery_error: Exception, *, supply_id: str,
                                  device_kind: str, label: str) -> None:
        delay = self._reconnect_retry_delay(attempt)
        message = f"第 {attempt} 次重连失败：{recovery_error}；{delay:g} 秒后重试"
        logger.warning("主功放 %s重连失败 run_id=%s attempt=%s: %s", label, self.run_id, attempt, recovery_error)
        self._recovery_event(
            supply_id, "reconnecting", message, done=attempt, device_kind=device_kind, attempt=attempt,
        )
        try:
            self._wait_or_cancel(delay)
        except MeasurementCancelled:
            self._recovery_event(
                supply_id, "stopping", "已请求停止，正在安全下电", device_kind=device_kind, attempt=attempt,
            )
            raise

    def _recover_sweep_power(self, error: PowerCommunicationError, frequency: Frequency) -> None:
        port = self._power_recovery
        assert port is not None
        attempt = 0
        while True:
            try:
                self._check_cancelled()
                self._recover_supply(error, verify_bias=True)
                self._check_cancelled()
            except MeasurementCancelled:
                self._recovery_event(error.supply_id, "stopping", "已请求停止，正在安全下电")
                raise
            except DeviceCapabilityError as recovery_error:
                # 身份、配置或保护能力不满足时不自动续测，也不在状态未知时关偏置。
                message = f"电源 {error.supply_id} 恢复失败，偏置状态待人工确认: {recovery_error}"
                port.hold_power_shutdown(message, supply_id=error.supply_id)
                self._recovery_event(error.supply_id, "failed", message)
                raise MeasurementError(message) from error
            except (ProtocolError, OSError, RuntimeError, ValueError) as recovery_error:
                attempt += 1
                self._wait_for_reconnect_retry(
                    attempt, recovery_error, supply_id=error.supply_id,
                    device_kind="power_supply", label="电源",
                )
            else:
                break
        self._recovery_event(error.supply_id, "recovered", f"供电核验通过，重扫 {frequency.key} GHz")

    def _recover_sweep_spectrum(self, error: SpectrumAnalyzerCommunicationError, frequency: Frequency) -> None:
        spectrum, power = self._spectrum_recovery, self._power_recovery
        assert spectrum is not None and power is not None

        def report(phase: str, message: str, *, attempt: int = 0) -> None:
            self._recovery_event(
                "", phase, message, device_kind="spectrum_analyzer", attempt=attempt,
            )

        logger.warning("主功放频谱仪通信故障 run_id=%s: %s", self.run_id, error, exc_info=error)
        attempt = 0
        while True:
            try:
                self._check_cancelled()
                report("reconnecting", "正在确认射频已关闭，再重连原地址", attempt=attempt + 1)
                self.inst_ctrl.rf_output_off()
                power.confirm_rf_off()
                spectrum.recover_spectrum_analyzer(check_cancelled=self._check_cancelled)
                report("verifying", "频谱仪已重连，正在核验活动偏置通道", attempt=attempt + 1)
                spectrum.verify_active_bias(check_cancelled=self._check_cancelled)
                self._check_cancelled()
            except PowerCommunicationError as power_error:
                # 频谱仪链路先报错时，直流掉线可能直到这次核验才被发现。
                # 电源恢复会重新核验全部活动通道，不能直接使用故障点的读数。
                self._recover_sweep_power(power_error, frequency)
                break
            except MeasurementCancelled:
                report("stopping", "已请求停止，正在安全下电", attempt=attempt + 1)
                raise
            except DeviceCapabilityError as recovery_error:
                message = f"频谱仪故障后未能恢复测量：{recovery_error}（原始故障：{error}）"
                report("failed", message, attempt=attempt + 1)
                raise MeasurementError(message) from recovery_error
            except (ProtocolError, OSError, RuntimeError, ValueError) as recovery_error:
                attempt += 1
                self._wait_for_reconnect_retry(
                    attempt, recovery_error, supply_id="", device_kind="spectrum_analyzer", label="频谱仪",
                )
            else:
                break
        report("recovered", f"频谱仪和供电核验通过，重扫 {frequency.key} GHz")

    def _sweep_with_recovery(self, frequency, *, frequency_index, frequency_count):
        while True:
            self._check_cancelled()
            try:
                return self.perform_power_sweep(
                    frequency.ghz, frequency_index=frequency_index, frequency_count=frequency_count,
                )
            except PowerCommunicationError as error:
                self._remember_recovery_cleanup(error)
                if self._power_recovery is None:
                    raise
                try:
                    self._recover_sweep_power(error, frequency)
                finally:
                    recovery_error = sys.exception()
                    if recovery_error is not None:
                        extend_cleanup_failures(
                            recovery_error, getattr(error, "cleanup_failures", ())
                        )
            except SpectrumAnalyzerCommunicationError as error:
                self._remember_recovery_cleanup(error)
                if self._spectrum_recovery is None or self._power_recovery is None:
                    raise
                try:
                    self._recover_sweep_spectrum(error, frequency)
                finally:
                    recovery_error = sys.exception()
                    if recovery_error is not None:
                        extend_cleanup_failures(
                            recovery_error, getattr(error, "cleanup_failures", ())
                        )

    def _remember_recovery_cleanup(self, error: BaseException) -> None:
        failures = tuple(getattr(error, "cleanup_failures", ()))
        additions: list[tuple[str, BaseException | str]] = []
        for action, failure in failures:
            known = tuple(item[1] for item in self.recovered_cleanup_failures + tuple(additions))
            if not any(failure is error for error in known):
                additions.append((action, failure))
        self.recovered_cleanup_failures += tuple(additions)
        for action, failure in additions:
            logger.error(
                "主功放恢复前的局部清理失败 run_id=%s action=%s error=%s",
                self.run_id,
                action,
                failure,
            )

    def _power_off_with_recovery(self, power_off: Callable[[], None]) -> None:
        port = self._power_recovery
        try:
            power_off()
        except CleanupError as error:
            fault = self._power_communication_fault(error)
            if fault is None or port is None:
                raise
            try:
                self._recover_supply(fault, verify_bias=False)
            except (ProtocolError, OSError, RuntimeError, ValueError) as recovery_error:
                message = f"安全下电未完成，偏置状态待人工确认: {recovery_error}"
                port.hold_power_shutdown(message, supply_id=fault.supply_id)
                self._recovery_event(fault.supply_id, "failed", message)
                raise error from recovery_error
            try:
                power_off()
            except (ProtocolError, OSError, RuntimeError, ValueError) as retry_error:
                message = f"安全下电重试失败，偏置状态待人工确认: {retry_error}"
                port.hold_power_shutdown(message, supply_id=fault.supply_id)
                self._recovery_event(fault.supply_id, "failed", message)
                error.failures = tuple(getattr(error, "failures", ())) or (
                    FailureRecord("安全下电", error),
                )
                error.failures += (FailureRecord("安全下电重试", retry_error),)
                error.args = (f"{error}；安全下电重试失败: {retry_error}",)
                raise error from retry_error
            self._recovery_event(fault.supply_id, "recovered", "通信已恢复，安全下电已完成")

    @staticmethod
    def _power_communication_fault(error):
        if isinstance(error, PowerCommunicationError):
            return error
        for failure in getattr(error, "failures", ()):
            found = AmplifierMeasurementService._power_communication_fault(failure.error)
            if found is not None:
                return found
        return None

    def run(self) -> dict[str, Any]:
        results = self._results
        try:
            self._check_cancelled()
            if self.inputs.driver_enabled:
                self.inst_ctrl.setup_driver_amplifier_power()
            self.inst_ctrl.setup_dut_power()
            self.inst_ctrl.power_on_sequence()
            self._wait_or_cancel(2)
            frequencies = tuple(self.inputs.frequencies)
            for frequency_index, frequency in enumerate(frequencies):
                self._check_cancelled()
                results[frequency.key] = self._sweep_with_recovery(
                    frequency,
                    frequency_index=frequency_index,
                    frequency_count=len(frequencies),
                )
            result = {"results": results, "configuration_snapshot": self.configuration_snapshot}
        finally:
            self._finish_action(
                lambda: self._cleanup_amplifier(self.inst_ctrl.power_off_sequence),
                "主功放安全清理",
            )
        self._check_cancelled()
        self._save(result)
        return result

    def _cleanup_amplifier(self, power_off: Callable[[], None]) -> CleanupRecord:
        return super()._cleanup(lambda: self._power_off_with_recovery(power_off))

    def _finish_action(
        self, action: Callable[[], CleanupRecord], description: str
    ) -> None:
        primary = sys.exception()
        if primary is not None and not isinstance(primary, MeasurementCancelled):
            logger.error("主功放测量异常 run_id=%s", self.run_id, exc_info=primary)
        try:
            finish_cleanup_with_events(
                action,
                events=self.cleanup_events,
                run_id=self.run_id,
                stage="amplifier",
                operation_id=self.cleanup_operation_id,
                reason="amplifier_cleanup",
                additional_failures=self.recovered_cleanup_failures,
                primary=primary,
            )
        except Exception:
            logger.exception("%s失败 run_id=%s", description, self.run_id)
            raise


__all__ = [
    "ResultRepository",
    "NullEventSink",
    "CableLossService",
    "DriverMappingError",
    "DriverPowerMappingService",
    "AmplifierMeasurementService",
]
