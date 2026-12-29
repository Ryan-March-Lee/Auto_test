"""测量会话与安全清理端口。

application 只依赖这里的协议：测量服务通过注入的测量会话执行
RF -> 电源 -> 连接 的统一安全清理，不再导入 ``instrument.flow`` 的具体实现。
清理结果是结构化记录，失败时以 ``SafetyCleanupError`` 携带记录抛出，调用方
必须把该错误当作明确的运行终态，而不是只写一条日志。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Protocol, runtime_checkable

from application.errors import CleanupError, FailureRecord
from application.ports.measurement_instrument import (
    MainAmplifierPowerPort,
    MeasurementInstrumentPort,
)


__all__ = [
    "CleanupRecord",
    "CleanupStepStatus",
    "MeasurementSessionBinding",
    "MeasurementSessionPort",
    "ReconnectableMeasurementSessionBinding",
    "ReconnectableMeasurementSessionPort",
    "SafetyCleanupError",
    "SafetyCleanupPort",
]


class CleanupStepStatus(str, Enum):
    """单个安全清理动作的结果。"""

    PERFORMED = "performed"
    SKIPPED = "skipped"
    FAILED = "failed"
    UNKNOWN = "unknown"
    """无法从清理结果判定该步骤的状态；绝不代表已安全跳过。"""


@dataclass(frozen=True)
class CleanupRecord:
    """一次安全清理的结构化结果。

    ``rf_output``、``power_supplies`` 和 ``resources`` 分别记录 RF 关闭、
    电源关闭和连接释放的执行状态；``errors`` 保存全部失败的文本描述，
    ``failures`` 逐项保存失败动作（动作名 + 说明），使多故障聚合可以按动作追溯，
    而不是只剩一串消息。

    只填 ``failures`` 的记录同样算失败：``__post_init__`` 用失败说明补齐
    ``errors``，避免出现“有失败动作却报告成功”的记录。
    """

    rf_output: CleanupStepStatus
    power_supplies: CleanupStepStatus
    resources: CleanupStepStatus
    errors: tuple[str, ...] = ()
    failures: tuple[FailureRecord, ...] = ()

    def __post_init__(self) -> None:
        if self.failures and not self.errors:
            object.__setattr__(
                self, "errors", tuple(item.message() for item in self.failures)
            )

    @property
    def succeeded(self) -> bool:
        """所有动作都完成或按边界跳过时返回 True。"""
        return not self.errors and not self.failures

    def to_dict(self) -> dict[str, Any]:
        """返回可写入运行记录的结果文档。"""
        return {
            "rf_output": self.rf_output.value,
            "power_supplies": self.power_supplies.value,
            "resources": self.resources.value,
            "errors": list(self.errors),
            "failures": [
                {"action": record.action, "message": record.message()}
                for record in self.failures
            ],
            "succeeded": self.succeeded,
        }


class SafetyCleanupError(CleanupError):
    """安全清理失败；``record`` 是本次清理的完整结构化结果。

    消息与 ``errors`` 覆盖记录里的全部失败：优先使用逐动作的 ``failures``，只有文本
    消息（例如从运行记录反序列化、或调用方直接构造记录）时按文本补充，不丢任何一项。
    """

    def __init__(self, record: CleanupRecord) -> None:
        self.record = record
        covered = {item.message() for item in record.failures}
        failures: list[FailureRecord | str] = list(record.failures)
        failures.extend(
            message for message in record.errors if message not in covered
        )
        super().__init__("测量安全清理存在失败", failures)


@runtime_checkable
class SafetyCleanupPort(Protocol):
    """测量会话的安全清理端口。"""

    def cleanup(
        self,
        *,
        power_cleanup: Callable[[], None] | None = None,
        release_resources: bool = True,
    ) -> CleanupRecord:
        """按 RF -> 电源 -> 连接 顺序清理并返回结构化记录。

        失败时必须抛出 :class:`SafetyCleanupError`，异常携带的记录描述每个
        动作的状态和错误；成功时返回所有动作都已完成或按边界跳过的记录。
        """


@runtime_checkable
class MeasurementSessionPort(Protocol):
    """一次测量使用的设备会话。

    会话把设备控制端口和它的安全清理端口绑定在同一生命周期边界内；
    application 只依赖本协议，不导入任何具体 flow 实现。
    """

    @property
    def instrument(self) -> MeasurementInstrumentPort:
        """返回本次测量使用的设备控制端口。"""

    def cleanup(
        self,
        *,
        power_cleanup: Callable[[], None] | None = None,
        release_resources: bool = True,
    ) -> CleanupRecord:
        """执行安全清理并返回结构化记录。"""


@dataclass(frozen=True)
class MeasurementSessionBinding:
    """把测量端口和安全清理端口绑定为一个测量会话。

    绑定在构造阶段校验两个端口：清理端口必须提供可调用的 ``cleanup()``，避免
    测量动作执行后才在 ``finally`` 清理时才发现注入对象无效。
    """

    instrument: MeasurementInstrumentPort
    safety_cleanup: SafetyCleanupPort

    def __post_init__(self) -> None:
        if self.instrument is None:
            raise ValueError("测量会话必须包含 instrument")
        if self.safety_cleanup is None:
            raise ValueError("测量会话必须包含 safety_cleanup")
        if not callable(getattr(self.safety_cleanup, "cleanup", None)):
            raise ValueError("测量会话的 safety_cleanup 必须提供 cleanup() 方法")

    def cleanup(
        self,
        *,
        power_cleanup: Callable[[], None] | None = None,
        release_resources: bool = True,
    ) -> CleanupRecord:
        return self.safety_cleanup.cleanup(
            power_cleanup=power_cleanup,
            release_resources=release_resources,
        )


@runtime_checkable
class ReconnectableMeasurementSessionPort(MeasurementSessionPort, Protocol):
    """支持显式续测重连与按阶段下电的测量会话端口（S3.2）。

    显式继续安全门在持有同一 ``ResumeSessionLease`` 时通过本端口重新初始化/重连
    仪器（``reconnect``）与释放本阶段电源输出（``power_off_for_stage``），再执行
    安全启动顺序；清理仍复用 ``cleanup``（RF -> 电源 -> 连接）。
    """

    def reconnect(self) -> MeasurementInstrumentPort:
        """重新建立/初始化仪器连接并返回本次测量使用的设备控制端口。"""

    def power_off_for_stage(self, stage: str) -> None:
        """按目标阶段关闭其管理的电源输出（驱放或 DUT 上电通道）。"""


class ReconnectableMeasurementSessionBinding:
    """把测量端口、重连工厂和安全清理端口绑定为可重连的测量会话。

    ``reconnect_factory`` 返回已重新连接/初始化的设备控制端口（或其工厂由
    ``app/gui_runtime.py`` 在组合边界按冻结硬件快照装配）；若端口变化，后续
    ``instrument`` 与 ``cleanup`` 均指向当前端口对应的安全清理端口。未注入
    ``reconnect_factory`` 时仅返回既有 ``instrument``（已由外部完成重连）。
    """

    def __init__(
        self,
        instrument: MeasurementInstrumentPort,
        safety_cleanup: SafetyCleanupPort,
        *,
        reconnect_factory: Callable[[], MeasurementInstrumentPort] | None = None,
        cleanup_factory: Callable[[MeasurementInstrumentPort], SafetyCleanupPort] | None = None,
    ) -> None:
        if instrument is None:
            raise ValueError("测量会话必须包含 instrument")
        if safety_cleanup is None or not callable(getattr(safety_cleanup, "cleanup", None)):
            raise ValueError("测量会话的 safety_cleanup 必须提供 cleanup() 方法")
        if reconnect_factory is not None and not callable(reconnect_factory):
            raise ValueError("reconnect_factory 必须是可调用对象或 None")
        if cleanup_factory is not None and not callable(cleanup_factory):
            raise ValueError("cleanup_factory 必须是可调用对象或 None")
        self._reconnect_factory = reconnect_factory
        self._cleanup_factory = cleanup_factory
        self._active_instrument: MeasurementInstrumentPort = instrument
        self._active_cleanup: SafetyCleanupPort = safety_cleanup

    @property
    def instrument(self) -> MeasurementInstrumentPort:
        return self._active_instrument

    def reconnect(self) -> MeasurementInstrumentPort:
        if self._reconnect_factory is not None:
            port = self._reconnect_factory()
            if port is None:
                raise ValueError("reconnect_factory 未返回有效测量端口")
            self._active_instrument = port
            if self._cleanup_factory is not None:
                cleanup = self._cleanup_factory(port)
                if cleanup is None or not callable(getattr(cleanup, "cleanup", None)):
                    raise ValueError("cleanup_factory 未返回有效的安全清理端口")
                self._active_cleanup = cleanup
        return self._active_instrument

    def power_off_for_stage(self, stage: str) -> None:
        target: MeasurementInstrumentPort = self._active_instrument
        if stage == "driver_mapping":
            target.power_off_driver()
        elif stage == "amplifier":
            # 生产端口统一关断：RF OFF -> Driver 逆序 -> DUT 安全规则；残留释放同样覆盖两组。
            if isinstance(target, MainAmplifierPowerPort):
                target.power_off_main_amplifier()
            else:
                target.power_off_sequence()

    def cleanup(
        self,
        *,
        power_cleanup: Callable[[], None] | None = None,
        release_resources: bool = True,
    ) -> CleanupRecord:
        return self._active_cleanup.cleanup(
            power_cleanup=power_cleanup,
            release_resources=release_resources,
        )
