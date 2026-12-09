"""与 UI 无关的不可变测量事件值对象。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, TypeAlias


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class MeasurementEvent:
    run_id: str
    timestamp: datetime = field(default_factory=_now)


@dataclass(frozen=True)
class ProgressEvent(MeasurementEvent):
    fraction: float = 0.0
    stage: str = ""


@dataclass(frozen=True, kw_only=True)
class RecoveryProgressEvent(MeasurementEvent):
    """仪器恢复的阶段进度，独立于测量进度及测量终态。"""

    phase: str
    supply_id: str
    message: str
    done: int = 0
    total: int = 0
    device_kind: str = "power_supply"
    attempt: int = 0


@dataclass(frozen=True)
class MessageEvent(MeasurementEvent):
    message: str = ""
    level: str = "info"


@dataclass(frozen=True)
class RealtimeDataEvent(MeasurementEvent):
    measurement: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckpointEvent(MeasurementEvent):
    checkpoint: str = ""
    prompt: str = ""
    required: bool = True


@dataclass(frozen=True)
class CompletedEvent(MeasurementEvent):
    result_id: str = ""


@dataclass(frozen=True)
class StoppedEvent(MeasurementEvent):
    reason: str = ""
    emergency: bool = False


@dataclass(frozen=True)
class FailedEvent(MeasurementEvent):
    error_type: str = ""
    message: str = ""


MeasurementEventType: TypeAlias = (
    ProgressEvent | RecoveryProgressEvent | MessageEvent | RealtimeDataEvent | CheckpointEvent |
    CompletedEvent | StoppedEvent | FailedEvent
)


__all__ = [
    "MeasurementEvent",
    "MeasurementEventType",
    "ProgressEvent",
    "RecoveryProgressEvent",
    "MessageEvent",
    "RealtimeDataEvent",
    "CheckpointEvent",
    "CompletedEvent",
    "StoppedEvent",
    "FailedEvent",
]
