"""纯 Python 的 GUI 测量状态契约。

本模块只描述页面可以消费的状态和结果，不创建 worker，不读取结果文件，
也不依赖 Qt、硬件端口或持久化模型。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from application.dto.measurement_requests import StageResultDigest
from application.dto.measurement_results import (
    DriverPowerMappingMeasurementResult,
    MeasurementStatus,
    MeasurementType,
)
from application.lifecycle import MeasurementLifecycle
from domain.measurement.values import Frequency


class MeasurementKind(str, Enum):
    CABLE_LOSS = "cable_loss"
    DRIVER_MAPPING = "driver_mapping"
    AMPLIFIER = "amplifier"


#: 页面测量入口 → 正式测量类型。仿真运行按正式测量类型索引场景与校准输入；
#: 页面、worker 工厂与 Mock 完成载荷共用这一份映射，避免各写一套别名。
MEASUREMENT_TYPES: Mapping[MeasurementKind, MeasurementType] = MappingProxyType(
    {
        MeasurementKind.CABLE_LOSS: MeasurementType.CABLE_LOSS,
        MeasurementKind.DRIVER_MAPPING: MeasurementType.DRIVER_POWER_MAPPING,
        MeasurementKind.AMPLIFIER: MeasurementType.AMPLIFIER,
    }
)


def _freeze(value: Any) -> Any:
    """递归冻结页面边界上的常见容器，保留标量和业务对象引用。"""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze(item) for item in value)
    return value


@dataclass(frozen=True)
class MeasurementResultReference:
    """页面结果的来源引用，不包含文件路径或持久化格式。"""

    result_id: str
    kind: MeasurementKind
    value: Any
    source: str = "controller"

    def __post_init__(self) -> None:
        if not isinstance(self.kind, MeasurementKind):
            raise TypeError("kind 必须是 MeasurementKind")
        if not isinstance(self.result_id, str):
            raise TypeError("result_id 必须是字符串")
        if not isinstance(self.source, str):
            raise TypeError("source 必须是字符串")
        if not self.result_id.strip():
            raise ValueError("result_id 不能为空")
        if not self.source.strip():
            raise ValueError("结果来源不能为空")
        object.__setattr__(self, "value", _freeze(self.value))


@dataclass(frozen=True)
class StageResultSelection:
    """用户在页面上显式选择的阶段结果文件。

    ``path`` 是文件选择器给出的阶段结果文件路径；页面只把它当作不透明输入保存，
    不读取、不解析，也不用它替代应用层的阶段/类型/schema 校验。``filename`` 与
    ``created_at`` 只用于向用户回显来源文件和测量时间。``digest`` 是选择那一刻由
    阶段结果仓库给出的 SHA-256 与文件大小：启动时组装层据此复核文件没有被替换，
    页面不自行计算摘要。
    """

    path: str
    filename: str
    created_at: str
    digest: StageResultDigest

    def __post_init__(self) -> None:
        for name in ("path", "filename", "created_at"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} 必须是字符串")
            if not value.strip():
                raise ValueError(f"{name} 不能为空")
        if not isinstance(self.digest, StageResultDigest):
            raise TypeError("digest 必须是 StageResultDigest")


@dataclass(frozen=True)
class MeasurementViewState:
    """测量页面共享的不可变状态快照。"""

    kind: MeasurementKind
    status: MeasurementStatus = MeasurementStatus.IDLE
    progress: int = 0
    message: str = ""
    error_text: str | None = None
    stop_reason: str | None = None
    result: MeasurementResultReference | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, MeasurementKind):
            raise TypeError("kind 必须是 MeasurementKind")
        if not isinstance(self.status, MeasurementStatus):
            raise TypeError("status 必须是 MeasurementStatus")
        if not 0 <= self.progress <= 100:
            raise ValueError("progress 必须在 0 到 100 之间")
        if self.status is MeasurementStatus.FAILED and not self.error_text:
            raise ValueError("failed 状态必须包含 error_text")
        if self.status is MeasurementStatus.CANCELLED and not self.stop_reason:
            raise ValueError("取消状态必须包含 stop_reason")
        if self.result is not None and self.result.kind is not self.kind:
            raise ValueError("结果类型必须与测量类型一致")

    def transition(self, status: MeasurementStatus, **changes: Any) -> "MeasurementViewState":
        """按 GUI 生命周期转换状态，非法路径统一抛出 ``ValueError``。"""
        lifecycle = MeasurementLifecycle(self.status)
        lifecycle.transition(status, reason=changes.get("stop_reason"), error=changes.get("error_text"))
        return replace(self, status=status, **changes)

    def prepare(self) -> "MeasurementViewState":
        return self.transition(MeasurementStatus.PREPARING, error_text=None, stop_reason=None)

    def run(self, *, message: str = "") -> "MeasurementViewState":
        return self.transition(MeasurementStatus.RUNNING, message=message)

    def wait_for_continue(self, message: str = "") -> "MeasurementViewState":
        return self.transition(MeasurementStatus.WAITING_FOR_CONTINUE, message=message)

    def continue_running(self) -> "MeasurementViewState":
        return self.transition(MeasurementStatus.RUNNING)

    def stop(self, reason: str, *, stopping: bool = False) -> "MeasurementViewState":
        if not reason.strip():
            raise ValueError("停止原因不能为空")
        status = MeasurementStatus.STOPPING if stopping else MeasurementStatus.CANCELLED
        return self.transition(status, stop_reason=reason)

    def fail(self, error_text: str) -> "MeasurementViewState":
        if not error_text.strip():
            raise ValueError("错误文本不能为空")
        return self.transition(MeasurementStatus.FAILED, error_text=error_text)

    def finish(self, result: MeasurementResultReference) -> "MeasurementViewState":
        if result.kind is not self.kind:
            raise ValueError("结果类型必须与测量类型一致")
        return self.transition(MeasurementStatus.COMPLETED, progress=100, result=result)


@dataclass(frozen=True)
class PageResultState:
    """页面显示用的结构化行数据，不等同于持久化结果。"""

    kind: MeasurementKind
    rows: tuple[Mapping[str, Any], ...] = ()
    message: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, MeasurementKind):
            raise TypeError("kind 必须是 MeasurementKind")
        object.__setattr__(self, "rows", tuple(_freeze(row) for row in self.rows))
        object.__setattr__(self, "metadata", _freeze(self.metadata))


@dataclass(frozen=True)
class CableLossPageResultState(PageResultState):
    kind: MeasurementKind = MeasurementKind.CABLE_LOSS

    def __post_init__(self) -> None:
        if self.kind is not MeasurementKind.CABLE_LOSS:
            raise ValueError("CableLossPageResultState 的 kind 必须为 cable_loss")
        super().__post_init__()


@dataclass(frozen=True)
class DriverMappingPageResultState(PageResultState):
    kind: MeasurementKind = MeasurementKind.DRIVER_MAPPING

    def __post_init__(self) -> None:
        if self.kind is not MeasurementKind.DRIVER_MAPPING:
            raise ValueError("DriverMappingPageResultState 的 kind 必须为 driver_mapping")
        super().__post_init__()


@dataclass(frozen=True)
class DriverMappingPoint:
    """一个驱动映射功率点的唯一规范化形态（频率统一为 GHz）。"""

    frequency: float
    frequency_text: str
    input_power: float
    output_power: float
    gain: float

    def sweep_data(self) -> dict[str, list[float]]:
        """本点的扫频列；双端共用同一组列名，避免各写一套映射。"""
        return {
            "input_power_sg": [self.input_power],
            "output_power_driver": [self.output_power],
            "gain": [self.gain],
        }


@dataclass(frozen=True)
class DriverMappingNormalizedResult:
    """驱动映射结果的归一化产物：功率点序列与跳过的无效行数。"""

    points: tuple[DriverMappingPoint, ...]
    invalid_rows: int = 0

    @property
    def invalid(self) -> bool:
        return self.invalid_rows > 0


def _canonical_driver_frequency(raw: Any) -> tuple[float, str] | None:
    """把页面行/正式结果的频率标识统一成 ``(GHz, 显示文本)``。"""
    if isinstance(raw, str):
        try:
            frequency = Frequency.from_document_key(raw)
        except (TypeError, ValueError):
            return None
        return frequency.ghz, frequency.key
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value, str(value)


def _legacy_driver_mapping_points(rows: Any) -> DriverMappingNormalizedResult:
    points: list[DriverMappingPoint] = []
    invalid = 0
    for row in rows:
        if not isinstance(row, Mapping):
            invalid += 1
            continue
        raw = row.get("frequency", "")
        if raw is None or not str(raw).strip():
            invalid += 1
            continue
        canonical = _canonical_driver_frequency(raw)
        if canonical is None:
            invalid += 1
            continue
        try:
            input_power = float(row["input_power"])
            output_power = float(row["output_power"])
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue
        try:
            gain = float(row.get("gain", output_power - input_power))
        except (TypeError, ValueError):
            invalid += 1
            continue
        if not math.isfinite(gain):
            invalid += 1
            continue
        points.append(
            DriverMappingPoint(
                canonical[0], canonical[1], input_power, output_power, gain
            )
        )
    return DriverMappingNormalizedResult(tuple(points), invalid)


def _formal_driver_mapping_points(
    result: DriverPowerMappingMeasurementResult,
) -> DriverMappingNormalizedResult:
    points: list[DriverMappingPoint] = []
    invalid = 0
    for frequency_key, rows in result.sweep_rows().items():
        canonical = _canonical_driver_frequency(frequency_key)
        if canonical is None:
            invalid += len(rows)
            continue
        for row in rows:
            try:
                input_power = float(row["input_power_sg"])
                output_power = float(row["output_power_driver"])
                gain = float(row["gain"])
            except (KeyError, TypeError, ValueError):
                invalid += 1
                continue
            if not math.isfinite(gain):
                invalid += 1
                continue
            points.append(
                DriverMappingPoint(
                    canonical[0], canonical[1], input_power, output_power, gain
                )
            )
    return DriverMappingNormalizedResult(tuple(points), invalid)


def driver_mapping_points(value: Any) -> DriverMappingNormalizedResult | None:
    """把正式 DTO 与存量页面结果归一成同一功率点序列。

    ``DriverMappingPageResultState`` 是旧页面结果（``input_power``/``output_power``，
    ``gain`` 可省略）；``DriverPowerMappingMeasurementResult`` 是正式结果。无法显示的
    载荷返回 ``None``，调用方据此报告“不是正式结果模型”。归一化只在这里发生一次。
    """
    if isinstance(value, DriverMappingPageResultState):
        return _legacy_driver_mapping_points(value.rows)
    if isinstance(value, DriverPowerMappingMeasurementResult):
        return _formal_driver_mapping_points(value)
    return None


__all__ = [
    "MEASUREMENT_TYPES",
    "MeasurementKind",
    "MeasurementStatus",
    "MeasurementResultReference",
    "StageResultSelection",
    "MeasurementViewState",
    "PageResultState",
    "CableLossPageResultState",
    "DriverMappingPageResultState",
    "DriverMappingPoint",
    "DriverMappingNormalizedResult",
    "driver_mapping_points",
]
