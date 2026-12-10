"""Application-level assembly for hardware and offline measurement ports.

The factory keeps hardware construction out of measurement services.  It owns
exactly two things: opening the VISA resources named by a hardware assembly plan
and building the instrument session around them, and building an offline
simulated session.  Every configuration fact it needs — addresses, capability
ranges, power-supply identity fields, the channels each supply declares, the
explicit ``supply_id/CHx`` routes, log texts and the shutdown order — arrives in
:class:`instrument.assembly_plan.HardwareAssemblyPlan`, so this module never
reads a configuration key and a broken configuration never opens a VISA resource.

Power supplies are a **dynamic set**: the plan may route to one, two or five
supplies without a code change here.  A routed supply is connected,
identity-checked and initial-output-checked on its own, and ``_ConfiguredPowerSupply``
routes the explicit ``supply_id/CHx`` token to the driver built for that supply —
the routing key is the ``supply_id``, never the display label.

Logs always name a supply by its field short label: channel actions carry the
routing token (``DP8B1519/CH1``) and are printed as the short label plus channel
(``supply_channel_text``), and every connection writes one audit line with the
plan's identity text, the raw ``*IDN?`` reply and the identity verdict, so a log
entry maps to the physical label, can be traced to the exact device and says out
loud whether the two identities agree.

Resource ownership is explicit and the release order does not depend on this
split: everything opened here is closed here.  When assembly fails, the resources
opened so far are released in reverse order, then the ResourceManager, and the
original assembly error is the one that reaches the caller — a failed cleanup is
only logged.

硬件模式的配置权威是**当前运行目录内冻结的硬件配置快照**：生产组合根
:func:`app.gui_runtime.connect_instruments` 负责 manifest 校验、文件读取并注入配置
Mapping。本模块不读取文件，也不感知配置来源；它只校验传入的装配事实，并在任何 VISA
资源打开前完成计划校验。字符串路径加显式 ``config_loader`` 的入口仅为迁移期包装，
兼容清理阶段 G1 删除；instrument 自身不导入 infrastructure。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import pyvisa

from application.errors import (
    AutoTestError,
    CleanupError,
    DeviceCapabilityError,
    DeviceConnectionError,
    FailureRecord,
    PowerCommunicationError,
    ProtocolError,
    cause_of,
)
from domain.instruments.labels import IDENTITY_MISMATCHED, supply_identity_verdict

from ._logging import get_logger
from .assembly_plan import hardware_assembly_plan
from .drivers import ScpiPowerSupplyDriver, SignalGeneratorDriver, ScpiSpectrumAnalyzerDriver
from .measurement_adapter import PortMeasurementAdapter
from .power_control import PowerGroupPlan
from .power_protection import PowerProtectionSetup
from .power_recovery import PowerSupplyRecovery
from .recovery_scanning import RecoveryScannerFactory
from .power_supply_models import power_output_check_channels
from .session import ManagedInstrumentSession
from .spectrum_bandwidth import (
    SPECTRUM_RBW_MAX_HZ,
    SPECTRUM_RBW_MIN_HZ,
    SPECTRUM_VBW_MAX_HZ,
    SPECTRUM_VBW_MIN_HZ,
    apply_spectrum_analyzer_bandwidth,
    require_supported_spectrum_analyzer,
)
from .spectrum_recovery import SpectrumAnalyzerRecovery
from .transport import VisaScpiTransport
from .transport.scpi_transport import ScpiTransportError
from .transport.visa_transport import is_visa_transfer_failure
from .simulation import (
    SimulatedPowerSupply,
    SimulatedSignalGenerator,
    SimulatedSpectrumAnalyzer,
)

# 初始输出检查逐通道查询，检查范围由型号与配置决定。
POWER_OUTPUT_QUERY = "OUTP? {channel}"
# 通道状态既能回 "ON"/"OFF"，也可能回 1/0：只有这些值表示输出已关闭。
POWER_OUTPUT_OFF_STATES = frozenset({"0", "OFF"})

logger = get_logger(__name__)


def create_measurement_port(
    hardware_config: str | Path | Mapping[str, Any] | None = None,
    *,
    hardware_config_path: str | Path | None = None,
    mode: str = "hardware",
    config_loader: Callable[[str | Path], Mapping[str, Any]] | None = None,
    recovery_scanner_factory: RecoveryScannerFactory | None = None,
    dut_power_plan: PowerGroupPlan | None = None,
    driver_power_plan: PowerGroupPlan | None = None,
    recorder: Any = None,
):
    """Create a service port for hardware or offline simulation mode.

    ``hardware_config`` 是硬件装配配置 Mapping。**生产调用**由组合根
    :func:`app.gui_runtime.connect_instruments` 校验运行快照后读取并注入；instrument
    只消费配置事实，不读取文件。仿真模式不打开任何 VISA 资源，因此不需要配置。

    迁移期兼容包装：旧关键字 ``hardware_config_path`` 仍可用，但必须显式提供
    ``config_loader``，由调用方负责配置 I/O。字符串或 :class:`~pathlib.Path` 位置参数
    也走同一包装；没有加载器时直接失败，绝不隐式导入 infrastructure 或回退到默认
    配置文件。新旧配置参数同时提供时拒绝歧义；该包装登记在 G1 删除。

    仿真模式的上电计划由调用方显式传入；没有计划就是“没有受管电源输出”，不会
    自行猜一组 gate/drain 通道。硬件模式从装配计划的 ``dut_power_plan`` /
    ``driver_power_plan`` 取冻结顺序。

    Hardware construction owns the VISA manager and all resources through the
    returned session.  Validation of addresses, channels and power plans happens
    before any VISA resource is opened (see :mod:`instrument.assembly_plan`).
    """
    if hardware_config is not None and hardware_config_path is not None:
        raise ValueError("hardware_config 与 hardware_config_path 不能同时提供")
    if hardware_config_path is not None:
        hardware_config = hardware_config_path
    if mode == "hardware":
        if isinstance(hardware_config, (str, Path)):
            if not callable(config_loader):
                raise ValueError(
                    "hardware 模式的配置路径只能由迁移期包装使用，且必须显式提供 "
                    "config_loader；生产调用请注入已校验的硬件配置 Mapping"
                )
            hardware_config = config_loader(hardware_config)
        if not isinstance(hardware_config, Mapping):
            raise ValueError(
                "hardware 模式必须提供硬件配置 Mapping（hardware_config）；"
                "请先完成配置并点击“连接仪器”"
            )
        return _create_hardware_measurement_port(
            hardware_config,
            recorder=recorder,
            scanner_factory=recovery_scanner_factory,
        )
    if mode != "simulation":
        raise ValueError(f"不支持的测量端口模式: {mode}")

    dut_plan = dut_power_plan or PowerGroupPlan()
    driver_plan = driver_power_plan or PowerGroupPlan()
    spectrum = SimulatedSpectrumAnalyzer(recorder=recorder)
    session = ManagedInstrumentSession(
        SimulatedSignalGenerator(recorder),
        spectrum,
        SimulatedPowerSupply(recorder),
    )
    session.validate()
    session.connect()
    session.prepare()
    try:
        apply_spectrum_analyzer_bandwidth(spectrum)
    except (AutoTestError, RuntimeError, ValueError, TypeError) as error:
        try:
            session.close()
        except CleanupError as cleanup_error:
            raise error from cleanup_error
        raise
    return PortMeasurementAdapter(
        session,
        dut_power_plan=dut_plan,
        driver_power_plan=driver_plan,
    )


class _VisaSession(ManagedInstrumentSession):
    """Session variant that also releases the ResourceManager it owns."""

    def __init__(self, resource_manager, *devices, **kwargs):
        super().__init__(*devices, **kwargs)
        self.resource_manager = resource_manager
        self._resource_manager_closed = False

    def close(self, *args, **kwargs):
        # Keep the manager alive when device cleanup fails: SafetyInstrument-
        # Session deliberately retains failed resources so a later close() can
        # retry them.
        if self.state.value != "cleaned":
            super().close(*args, **kwargs)
        if not self._resource_manager_closed:
            self.resource_manager.close()
            self._resource_manager_closed = True

    @property
    def resources_closed(self) -> bool:
        return self._resource_manager_closed and self.state.value == "cleaned"


class _ConfiguredPowerSupply:
    """Power-supply port that routes explicit ``supply/channel`` tokens.

    Every method mirrors :class:`instrument.ports.PowerSupplyPort`; there is
    no attribute forwarding, so an unknown operation or channel fails at the
    call boundary instead of being routed by method name.

    The mapping key is the ``supply_id`` and is the only routing identity: a
    token physically routes by that key and never by the display label.
    ``supply_labels`` gives the field short label of each routed supply for logs
    and failure records (``DP8B1519``); the assembly plan already applied the
    configuration's naming rule, so this port only falls back to the routing key
    when a caller passes no label at all.
    """

    def __init__(
        self,
        supplies: Mapping[str, Any],
        *,
        supply_labels: Mapping[str, str] | None = None,
        recovery: PowerSupplyRecovery | None = None,
    ):
        if not supplies:
            raise ValueError("生产电源路由至少需要一个已配置电源")
        self.supplies = dict(supplies)
        self._recovery = recovery
        labels = dict(supply_labels or {})
        self.supply_labels = {name: str(labels.get(name) or name) for name in self.supplies}

    def label(self, supply_name: str) -> str:
        """返回已配置电源的短标签；未配置的电源返回原值，供错误消息使用。"""
        return self.supply_labels.get(supply_name) or str(supply_name)

    def connect(self, *, timeout_s: float = 10.0) -> None:
        for name, supply in self.supplies.items():
            logger.info("连接生产电源 %s", self.label(name))
            supply.connect(timeout_s=timeout_s)

    def close(self, *, timeout_s: float = 5.0) -> None:
        failures = []
        for name, supply in self.supplies.items():
            try:
                supply.close(timeout_s=timeout_s)
            except Exception as error:  # 单个电源关闭失败不阻止释放其余电源
                logger.warning("生产电源 %s 关闭失败: %s", self.label(name), error)
                failures.append(FailureRecord(self.label(name), error))
        if failures:
            raise CleanupError("power supply close failed", failures) from cause_of(failures)

    def set_voltage_v(self, channel: str, voltage_v: float, *, timeout_s: float = 5.0) -> None:
        supply, physical_channel = self._route(channel)
        supply.set_voltage_v(physical_channel, voltage_v, timeout_s=timeout_s)

    def set_current_limit_a(self, channel: str, current_a: float, *, timeout_s: float = 5.0) -> None:
        supply, physical_channel = self._route(channel)
        supply.set_current_limit_a(physical_channel, current_a, timeout_s=timeout_s)

    def set_voltage_protection_state(
        self, channel: str, enabled: bool, *, timeout_s: float = 5.0
    ) -> None:
        supply, physical_channel = self._route(channel)
        supply.set_voltage_protection_state(physical_channel, enabled, timeout_s=timeout_s)

    def set_current_protection_state(
        self, channel: str, enabled: bool, *, timeout_s: float = 5.0
    ) -> None:
        supply, physical_channel = self._route(channel)
        supply.set_current_protection_state(physical_channel, enabled, timeout_s=timeout_s)

    def set_voltage_protection(
        self, channel: str, voltage_protection_v: float, *, timeout_s: float = 5.0
    ) -> None:
        supply, physical_channel = self._route(channel)
        supply.set_voltage_protection(
            physical_channel, voltage_protection_v, timeout_s=timeout_s
        )

    def set_current_protection(
        self, channel: str, current_protection_a: float, *, timeout_s: float = 5.0
    ) -> None:
        supply, physical_channel = self._route(channel)
        supply.set_current_protection(
            physical_channel, current_protection_a, timeout_s=timeout_s
        )

    def set_output_enabled(self, channel: str, enabled: bool, *, timeout_s: float = 5.0) -> None:
        supply, physical_channel = self._route(channel)
        self._power_io(channel, supply.set_output_enabled, physical_channel, enabled, timeout_s=timeout_s)

    def read_output_enabled(self, channel: str, *, timeout_s: float = 5.0) -> bool:
        supply, physical_channel = self._route(channel)
        return self._power_io(channel, supply.read_output_enabled, physical_channel, timeout_s=timeout_s)

    def read_voltage_v(self, channel: str, *, timeout_s: float = 5.0) -> float:
        supply, physical_channel = self._route(channel)
        return self._power_io(channel, supply.read_voltage_v, physical_channel, timeout_s=timeout_s)

    def read_current_a(self, channel: str, *, timeout_s: float = 5.0) -> float:
        supply, physical_channel = self._route(channel)
        return self._power_io(channel, supply.read_current_a, physical_channel, timeout_s=timeout_s)

    @staticmethod
    def _power_io(channel: str, action: Callable[..., Any], *args: Any, timeout_s: float) -> Any:
        try:
            return action(*args, timeout_s=timeout_s)
        except ScpiTransportError as error:
            # 查询/写入/设置 VISA 超时都可能因会话断开而失败。格式错误、未连接状态
            # 和非传输异常保留原分类，不能误触发重连。
            if is_visa_transfer_failure(error):
                raise PowerCommunicationError(channel, error) from error
            raise

    def recover_supply(
        self,
        supply_id: str,
        *,
        report: Callable[..., None],
        check_cancelled: Callable[[], None],
        verify_bias: bool,
        active_channels: Iterable[str] | None = None,
    ) -> None:
        """仅恢复指定电源。复测前核验调用方明确给出的所有活动通道。"""
        check_cancelled()
        if self._recovery is None or supply_id not in self.supplies:
            raise DeviceCapabilityError(f"电源 {self.label(supply_id)} 没有可用的重连计划")
        if self.supplies[supply_id].closed:
            raise DeviceConnectionError(f"电源 {self.label(supply_id)} 驱动已关闭")
        self._recovery.recover(
            self.supplies,
            supply_id,
            report=report,
            check_cancelled=check_cancelled,
            verify_bias=verify_bias,
            active_channels=active_channels,
        )

    def verify_active_bias(self, active_channels: Iterable[str], *, check_cancelled: Callable[[], None]) -> None:
        if self._recovery is None:
            raise DeviceCapabilityError("没有可用的电源核验计划")
        self._recovery.verify_active_bias(self.supplies, active_channels, check_cancelled=check_cancelled)

    def set_voltage(self, channel: str, voltage_v: float, *, timeout_s: float = 5.0) -> None:
        self.set_voltage_v(channel, voltage_v, timeout_s=timeout_s)

    def set_current_limit(self, channel: str, current_a: float, *, timeout_s: float = 5.0) -> None:
        self.set_current_limit_a(channel, current_a, timeout_s=timeout_s)

    def read_voltage(self, channel: str, *, timeout_s: float = 5.0) -> float:
        return self.read_voltage_v(channel, timeout_s=timeout_s)

    def read_current(self, channel: str, *, timeout_s: float = 5.0) -> float:
        return self.read_current_a(channel, timeout_s=timeout_s)

    def _route(self, channel: str):
        try:
            supply_name, physical_channel = str(channel).split("/", 1)
        except ValueError as error:
            raise ValueError(f"未配置的生产电源通道: {channel}") from error
        supply = self.supplies.get(supply_name)
        if supply is None:
            raise ValueError(f"未配置的生产电源通道: {channel}")
        return supply, physical_channel


def _open_resource_manager() -> Any:
    """创建 VISA 资源管理器；驱动库或底层库失败都属于连接问题。

    只翻译 pyvisa 库错误与操作系统级错误；调用参数错误仍保持 ``TypeError`` /
    ``ValueError``，不会被伪装成“设备连不上”。
    """
    try:
        return pyvisa.ResourceManager()
    except (pyvisa.errors.Error, OSError) as error:
        raise DeviceConnectionError(f"无法创建 VISA 资源管理器: {error}") from error


def _open_device(manager: Any, address: str, label: str) -> Any:
    """打开一个 VISA 资源；连接层失败统一成 :class:`DeviceConnectionError`。

    只翻译 pyvisa 的连接层错误，其余异常原样上抛：装配层的配置错误仍然是
    ``ValueError``，不会被伪装成设备连接问题。
    """
    try:
        return manager.open_resource(address)
    except (pyvisa.errors.VisaIOError, OSError) as error:
        raise DeviceConnectionError(f"无法连接{label} {address}: {error}") from error


def _query(resource: Any, command: str, label: str) -> str:
    """在已打开的 VISA 资源上查询；命令层失败属于协议错误。"""
    try:
        return resource.query(command).strip()
    except (pyvisa.errors.VisaIOError, OSError) as error:
        raise ProtocolError(f"{label} 查询失败 ({command}): {error}") from error


def _create_hardware_measurement_port(
    config: Mapping[str, Any],
    *,
    scanner_factory: RecoveryScannerFactory | None,
    recorder=None,
):
    # 装配校验（地址、角色、通道）必须在创建任何 VISA 资源之前完成；计划是只读的，
    # 下面只按计划取事实，不再回读配置。配置 I/O 已由 app 组合根完成。
    plan = hardware_assembly_plan(config)
    if not callable(scanner_factory):
        raise ValueError("hardware 模式必须显式注入可调用的 recovery_scanner_factory")
    manager = _open_resource_manager()
    resources = []
    try:
        signal_resource = _open_device(manager, plan.signal.address, "信号源")
        resources.append(signal_resource)
        spectrum_resource = _open_device(manager, plan.spectrum.address, "频谱仪")
        resources.append(spectrum_resource)
        # 先经有明确 I/O 超时的 transport 验证身份；型号不支持时，在开电源及任何
        # 带宽写入前失败。该 transport 随后交给驱动复用，避免为同一资源重复包装。
        spectrum_transport = VisaScpiTransport(spectrum_resource, recorder=recorder)
        spectrum_identity = spectrum_transport.query("*IDN?").strip()
        require_supported_spectrum_analyzer(spectrum_identity)

        configured_supplies = {}
        # 顺序就是计划里 ``supplies`` 的顺序（按 ``supply_id`` 排序），急停顺序里的
        # 电源下标以同一顺序为准。
        for supply in plan.supplies:
            label = f"生产电源 {supply.label}"
            resource = _open_device(manager, supply.address, label)
            resources.append(resource)
            identity = _query(resource, "*IDN?", label)
            # 审计用的一行：这台电源在配置里的完整身份（型号（缩写设备码）· 完整设备码 ·
            # 设备键）、设备自己应答的 *IDN? 原文，以及两边的核对结论。日志里缩写设备码负责
            # 快速对应实物，完整设备码与结论负责最终追溯（步骤 14）。
            verdict_status, verdict = supply_identity_verdict(supply.full_code, identity)
            log_identity = (
                logger.warning if verdict_status == IDENTITY_MISMATCHED else logger.info
            )
            log_identity(
                "生产电源身份核对: %s；设备应答 *IDN? %s；核对结果 %s",
                supply.identity_text,
                identity,
                verdict,
            )
            model, output_channels = power_output_check_channels(plan, supply, identity)
            # 输出开着就禁止进入测量，无论该通道这次有没有被分配。
            checked = ", ".join(
                f"{supply.label}/{channel}" for channel in output_channels
            )
            states = []
            for channel in output_channels:
                states.append(
                    _query(
                        resource,
                        POWER_OUTPUT_QUERY.format(channel=channel),
                        f"{supply.label}/{channel}",
                    )
                )
            if any(state.upper() not in POWER_OUTPUT_OFF_STATES for state in states):
                raise DeviceCapabilityError(
                    f"{label} 初始输出未关闭，禁止上电测量（检查通道: {checked}）"
                )
            logger.info("生产电源 %s 连接成功，检查通道: %s", supply.label, checked)
            configured_supplies[supply.supply_id] = ScpiPowerSupplyDriver(
                VisaScpiTransport(resource, recorder=recorder), model=model,
            )

        signal = SignalGeneratorDriver(
            VisaScpiTransport(signal_resource, recorder=recorder),
            min_frequency_hz=plan.signal.min_frequency_hz,
            max_frequency_hz=plan.signal.max_frequency_hz,
            min_power_dbm=plan.signal.min_power_dbm,
            max_power_dbm=plan.signal.max_power_dbm,
        )
        # 上面已核对型号；使用该设备规格，不能依赖设备端的静默钳位。
        spectrum = ScpiSpectrumAnalyzerDriver(
            spectrum_transport,
            min_resolution_bandwidth_hz=SPECTRUM_RBW_MIN_HZ,
            max_resolution_bandwidth_hz=SPECTRUM_RBW_MAX_HZ,
            min_video_bandwidth_hz=SPECTRUM_VBW_MIN_HZ,
            max_video_bandwidth_hz=SPECTRUM_VBW_MAX_HZ,
        )
        # 路由键是 ``supply_id``；标签只用于日志、关闭失败记录与错误消息。
        power = _ConfiguredPowerSupply(
            configured_supplies,
            supply_labels=plan.supply_labels,
            recovery=PowerSupplyRecovery(
                manager, plan, scanner_factory=scanner_factory, recorder=recorder,
            ),
        )
        session = _VisaSession(
            manager,
            signal,
            spectrum,
            power,
            # 通道动作日志用 ``短标签/CHx``；物理路由仍是上面的 token。
            power_channel_labels=plan.channel_labels,
            shutdown_policy=plan.drain_shutdown_policy,
            halt_power_off_on_failure=True,
        )
        session.validate()
        try:
            session.connect()
        except (pyvisa.errors.VisaIOError, OSError) as error:
            # 驱动层没翻译的底层连接失败仍必须属于连接分类。
            raise DeviceConnectionError(f"设备连接失败: {error}") from error
        session.prepare()
        # 带宽只在装配时设一次：三个阶段复用同一台频谱仪与会话，RBW/VBW 是仪器内部
        # 的持续状态，改 span、换频点、结算阶段都不会把它改回去（已在本机型实测）。
        # 因此不需要在任一测量步骤里重复下发，也就不会为每个测量点增加命令。
        apply_spectrum_analyzer_bandwidth(spectrum)
        return PortMeasurementAdapter(
            session,
            dut_power_plan=plan.dut_power_plan,
            driver_power_plan=plan.driver_power_plan,
            qualified_power_channels=True,
            emergency_channels=plan.emergency_channels,
            power_channel_labels=plan.channel_labels,
            prepare_power_group=PowerProtectionSetup(configured_supplies, plan),
            reconnect_spectrum=SpectrumAnalyzerRecovery(
                manager, plan.spectrum.address, spectrum_identity, spectrum, recorder=recorder,
            ),
        )
    except Exception:  # 装配失败必须释放已打开的 VISA 资源后原样抛出
        for resource in reversed(resources):
            try:
                resource.close()
            except Exception as error:  # 释放失败只记录，装配异常才是终态
                logger.warning("装配失败后的 VISA 资源关闭也失败: %s", error)
        try:
            manager.close()
        except Exception as error:  # ResourceManager 释放失败同样只记录
            logger.warning("装配失败后的 ResourceManager 关闭也失败: %s", error)
        raise


__all__ = ["create_measurement_port"]
